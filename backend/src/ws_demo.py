"""Watch ClaimGuard's live updates from the command line (docs/REALTIME.md).

Signs in, gets a single-use ticket, opens the WebSocket (or the SSE stream), subscribes to the
given topics and prints every event as one JSON line. When the connection drops it reconnects
with backoff and resumes from the last seq it printed. Ctrl+C signs out and stops.

    python src/ws_demo.py --email reviewer@example.org --topics queue
    python src/ws_demo.py --email admin@example.org --topics rules.drafts,audit --resume 4180
    python src/ws_demo.py --email auditor@example.org --topics claim:CG-1 --sse
    python src/ws_demo.py --api https://claims.example.org --email reviewer@example.org --topics queue

The password is asked for and never echoed (or read from CLAIMGUARD_DEMO_PASSWORD); a two-step
code is asked for when the account needs one. Without --topics only the system topic arrives
(the heartbeat and the database state).
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import random
import sys
from typing import Any

import httpx
import websockets

STOP_CODES = {4401: "signed out or the session ended", 4403: "refused (origin or role)",
              4429: "too many live connections for this account"}


def socket_url(api: str) -> str:
    """https://host -> wss://host/api/v1/ws (http -> ws)."""
    base = api.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[len("https://"):] + "/api/v1/ws"
    if base.startswith("http://"):
        return "ws://" + base[len("http://"):] + "/api/v1/ws"
    raise SystemExit("--api must start with http:// or https://")


def parse_topics(text: str) -> list[str]:
    return [topic.strip() for topic in text.split(",") if topic.strip()]


def line(message: dict[str, Any]) -> str:
    """One printed line: control messages marked as such, events as they arrived."""
    if "op" in message:
        return f"# {json.dumps(message, separators=(',', ':'))}"
    return json.dumps(message, separators=(",", ":"))


class Demo:
    def __init__(self, api: str, email: str, topics: list[str], resume: int | None, sse: bool):
        self.api = api.rstrip("/")
        self.email = email
        self.topics = topics
        self.last_seq = resume
        self.sse = sse
        self.http = httpx.Client(base_url=self.api + "/api/v1", timeout=15)
        self.token = ""

    def sign_in(self) -> None:
        password = os.getenv("CLAIMGUARD_DEMO_PASSWORD") or getpass.getpass(f"Password for {self.email}: ")
        body: dict[str, Any] = {"email": self.email, "password": password}
        response = self.http.post("/auth/login", json=body)
        if response.status_code == 401 and response.json().get("code") == "two_step_required":
            body["code"] = input("Code from the authenticator app: ").strip()
            response = self.http.post("/auth/login", json=body)
        if response.status_code != 200:
            raise SystemExit(f"Sign-in failed ({response.status_code}): {response.json().get('error', '')}")
        self.token = response.json()["token"]
        self.http.cookies.clear()  # this client signs every request with its Bearer token

    def sign_out(self) -> None:
        if self.token:
            try:
                self.http.post("/auth/logout", headers={"Authorization": f"Bearer {self.token}"})
            except httpx.HTTPError:
                pass

    def ticket(self) -> str:
        response = self.http.post("/auth/ws-ticket", headers={"Authorization": f"Bearer {self.token}"})
        if response.status_code == 401:
            raise SystemExit("The session ended: sign in again.")
        response.raise_for_status()
        return response.json()["ticket"]

    def show(self, message: dict[str, Any]) -> None:
        if message.get("seq") is not None:
            self.last_seq = message["seq"]
        print(line(message), flush=True)

    async def run(self) -> None:
        backoff = 1.0
        while True:
            try:
                await (self._sse() if self.sse else self._socket())
                backoff = 1.0  # a clean end (an SSE stream's lifetime): reconnect at once
            except websockets.ConnectionClosed as closed:
                code = closed.rcvd.code if closed.rcvd else None
                if code in STOP_CODES:
                    raise SystemExit(f"Closed {code}: {STOP_CODES[code]}") from None
                print(f"# connection closed ({code}); reconnecting in {backoff:.0f} s", file=sys.stderr)
            except (OSError, httpx.HTTPError, websockets.InvalidStatus) as error:
                print(f"# cannot reach the API ({type(error).__name__}); retrying in {backoff:.0f} s", file=sys.stderr)
            await asyncio.sleep(backoff + random.random())
            backoff = min(30.0, backoff * 2)

    async def _socket(self) -> None:
        async with websockets.connect(socket_url(self.api), max_size=1_000_000) as ws:
            await ws.send(json.dumps({"op": "auth", "ticket": self.ticket()}))
            self.show(json.loads(await asyncio.wait_for(ws.recv(), 10)))
            if self.topics:
                await ws.send(json.dumps({"op": "subscribe", "topics": self.topics, "id": "topics"}))
            if self.last_seq is not None:
                await ws.send(json.dumps({"op": "resume", "last_seq": self.last_seq}))
            async for raw in ws:
                self.show(json.loads(raw))

    async def _sse(self) -> None:
        params = {"topics": ",".join(self.topics), "ticket": self.ticket()}
        headers = {"Last-Event-ID": str(self.last_seq)} if self.last_seq is not None else {}
        async with httpx.AsyncClient(base_url=self.api + "/api/v1", timeout=None) as client:
            async with client.stream("GET", "/events/stream", params=params, headers=headers) as response:
                if response.status_code != 200:
                    raise SystemExit(f"The stream was refused ({response.status_code}): {(await response.aread())[:200]!r}")
                async for text in response.aiter_lines():
                    if text.startswith("data: "):
                        self.show(json.loads(text[len("data: "):]))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python src/ws_demo.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("--api", default=os.getenv("CLAIMGUARD_API_URL", "http://127.0.0.1:8000"),
                        help="the API's address (default: CLAIMGUARD_API_URL or http://127.0.0.1:8000)")
    parser.add_argument("--email", required=True)
    parser.add_argument("--topics", default="", help="comma-separated, e.g. queue,claim:CG-1,audit")
    parser.add_argument("--resume", type=int, help="print the stored events after this seq first")
    parser.add_argument("--sse", action="store_true", help="use the SSE stream instead of the WebSocket")
    args = parser.parse_args(argv)
    socket_url(args.api)  # check it early
    demo = Demo(args.api, args.email, parse_topics(args.topics), args.resume, args.sse)
    demo.sign_in()
    try:
        asyncio.run(demo.run())
    except KeyboardInterrupt:
        pass
    finally:
        demo.sign_out()


if __name__ == "__main__":
    main()
