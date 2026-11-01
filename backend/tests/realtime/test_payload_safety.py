"""Events carry ids, statuses, counts and hashes ONLY (.claude/CLAUDE.md, docs/REALTIME.md).

Three layers of proof: every registered schema can only hold such values (so a later event type
that tries to carry text fails here); publish refuses anything that does not fit; and a scan of
everything stored and sent during real use finds no personal data, no free text, no secret."""

import json
import re
import types
import typing
import unittest

from pydantic import BaseModel

from api_app.realtime.events import EVENT_TYPES, ID_PATTERN, EventData, EventRefused, EventType, Id, build, register
from tests import pg_support
from tests.realtime.support import ACCOUNTS, RealtimeCase, receive_until
from tests.security.support import clean_claims

SHA256_PATTERN = r"^[0-9a-f]{64}$"
SAFE_WORD = r"^[a-z][a-z0-9_]{0,40}$"  # an enum value: a status, a stage, an action


def _unsafe(annotation, metadata) -> str | None:
    """Why a field type could hold free text, or None when it cannot."""
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        base, *extra = typing.get_args(annotation)
        return _unsafe(base, [*metadata, *extra])
    if origin in (typing.Union, types.UnionType):
        problems = [_unsafe(arg, metadata) for arg in typing.get_args(annotation) if arg is not type(None)]
        return next((p for p in problems if p), None)
    if origin is typing.Literal:
        bad = [v for v in typing.get_args(annotation)
               if not (isinstance(v, (int, bool)) or (isinstance(v, str) and re.fullmatch(SAFE_WORD, v)))]
        return f"Literal values {bad}" if bad else None
    if origin in (list, tuple):
        return next((p for p in (_unsafe(arg, metadata) for arg in typing.get_args(annotation) if arg is not Ellipsis) if p), None)
    if origin is dict:
        key, value = typing.get_args(annotation)
        return _unsafe(key, metadata) or _unsafe(value, [])
    if annotation in (int, bool, float):
        return None
    if annotation is str:
        patterns = [getattr(m, "pattern", None) for m in metadata]
        return None if any(p in (ID_PATTERN, SHA256_PATTERN) for p in patterns) else "a str without the id or hash pattern"
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return next((p for p in (_unsafe(f.annotation, f.metadata) for f in annotation.model_fields.values()) if p), None)
    return f"type {annotation!r}"


class SchemaTests(unittest.TestCase):
    def test_no_event_type_can_hold_free_text(self):
        self.assertTrue(EVENT_TYPES)
        for name, event_type in EVENT_TYPES.items():
            for field_name, field in event_type.data.model_fields.items():
                with self.subTest(event=name, field=field_name):
                    self.assertIsNone(_unsafe(field.annotation, field.metadata))

    def test_the_check_itself_catches_a_text_field(self):
        class Leaky(EventData):
            reason: str

        self.assertIsNotNone(_unsafe(Leaky.model_fields["reason"].annotation, Leaky.model_fields["reason"].metadata))

    def test_publish_refuses_anything_that_does_not_fit(self):
        class Probe(EventData):
            item: Id
            values: list[int] = []

        if "test.probe" not in EVENT_TYPES:
            register(EventType("test.probe", Probe, ("queue",)))
        build("test.probe", "queue", {"item": "CG-1"})  # fits
        refused = {
            "unregistered type": lambda: build("test.unknown", "queue", {}),
            "extra field": lambda: build("test.probe", "queue", {"item": "CG-1", "notes": "x"}),
            "text in an id": lambda: build("test.probe", "queue", {"item": "knee pain since May"}),
            "an email in an id": lambda: build("test.probe", "queue", {"item": "pat@example.org"}),
            "an email as claim_id": lambda: build("test.probe", "queue", {"item": "CG-1"}, claim_id="a@b.org"),
            "wrong topic": lambda: build("test.probe", "rules.drafts", {"item": "CG-1"}),
            "internal topic": lambda: build("test.probe", "_internal", {"item": "CG-1"}),
            "too large": lambda: build("test.probe", "queue", {"item": "CG-1", "values": list(range(1000))}),
            "audience missing on a per-account topic": lambda: build("test.counter", "jobs", {"n": 1}),
            "audience on a shared topic": lambda: build("test.counter", "queue", {"n": 1}, audience="u1"),
        }
        for label, attempt in refused.items():
            with self.subTest(label):
                with self.assertRaises(EventRefused):
                    attempt()


@pg_support.requires_postgres
class TrafficScanTests(RealtimeCase):
    def test_nothing_personal_or_secret_is_stored_or_sent(self):
        """Real use (sign-ins, tickets, uploads of real claims, sign-outs, role changes), then
        a scan of every stored event and every frame a socket received."""
        claims = clean_claims()[:3]
        watcher, _ = self.connect("administrator")
        self.subscribe(watcher, "system", "queue", "audit", "rules.drafts", "jobs",
                       *[f"claim:{claim['claim_id']}" for claim in claims])
        tickets = [self.ticket(who) for who in ("reviewer", "auditor")]
        upload = self.client.post("/api/v1/ingest/jsonl", headers=self.bearer("reviewer"),
                                  json={"text": "\n".join(json.dumps(c) for c in claims)})
        self.assertEqual(upload.status_code, 200, upload.text[:300])
        self.client.post("/api/v1/auth/logout", headers=self.bearer("auditor"))
        self.client.patch(f"/api/v1/users/{self.users['reviewer2']['user_id']}", json={"active": False},
                          headers=self.bearer("administrator"))
        self.publish("queue", 1)
        _, frames = receive_until(watcher, lambda m: m.get("type") == "test.counter")

        with pg_support.psycopg.connect(self.database_url) as connection:
            stored = connection.execute("SELECT type, topic, claim_id, job_id, audience, data FROM app.realtime_events").fetchall()
        self.assertTrue(any(row[0] == "session.ended" for row in stored))  # the scan covers real events
        haystack = json.dumps([list(map(str, row)) for row in stored]) + json.dumps(frames)

        forbidden = [*tickets, *self.tokens.values()]
        for email, name in ACCOUNTS.values():
            forbidden += [email, name]
        for claim in claims:
            forbidden += [str(claim[key]) for key in ("patient_id", "member_id") if claim.get(key)]
            if claim.get("notes"):
                forbidden.append(str(claim["notes"]))
        for value in forbidden:
            self.assertNotIn(value, haystack)
        self.assertNotIn("@", haystack)
