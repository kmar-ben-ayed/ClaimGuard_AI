"""What a real-time event may contain, who may receive it, and the one way to publish it.

Every event is {seq, type, ts, claim_id?, job_id?, data}. It carries ids, statuses, counts and
hashes ONLY: never a patient or member id, a note, a reason, explanation or rule text, an email
or a name. That is not left to each producer's care: every event type has a schema here whose
fields can only be an id (letters, digits and ._:- , so no "@" and no spaces), a SHA-256, a
number, a flag or one of a fixed set of words. A value that does not fit is refused before it
is stored. Clients fetch any detail over the authenticated REST API.

Topics decide who receives an event, mirroring the REST read rules:

    system         every signed-in role      the hub's own state (outage, restart)
    queue          every signed-in role      review queue changes
    claim:<id>     every signed-in role      one claim's changes
    jobs           reviewer, administrator   the subscriber's OWN jobs only (event audience)
    audit          every signed-in role      the audit log's tail (as GET /audit/events)
    rules.drafts   administrator             rule drafting
    _internal      nobody                    the hubs' own signals (a session ended)
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from db.connection import acting_as

ID_PATTERN = r"^[A-Za-z0-9._:-]{1,128}$"
Id = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
MAX_EVENT_BYTES = 2048
NOTIFY_CHANNEL = "cg_realtime"

ROLES = ("auditor", "reviewer", "administrator")
READERS = frozenset(ROLES)


@dataclass(frozen=True)
class TopicRule:
    roles: frozenset[str]
    # Events on this topic name one account (Event.audience): only it receives them.
    per_account: bool = False
    # A topic that takes an id after a colon (claim:<id>).
    takes_id: bool = False
    # Administrator topics follow the admin two-step rule (CLAIMGUARD_REQUIRE_ADMIN_TWO_STEP).
    admin_two_step: bool = False


TOPICS: dict[str, TopicRule] = {
    "system": TopicRule(READERS),
    "queue": TopicRule(READERS),
    "claim": TopicRule(READERS, takes_id=True),
    "jobs": TopicRule(frozenset({"reviewer", "administrator"}), per_account=True),
    "audit": TopicRule(READERS),
    "rules.drafts": TopicRule(frozenset({"administrator"}), admin_two_step=True),
    "_internal": TopicRule(frozenset()),
}


class TopicError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def topic_family(topic: str) -> str:
    """'claim:CG-1' -> 'claim'. Raises TopicError for a topic that does not exist."""
    if not isinstance(topic, str) or len(topic) > 160:
        raise TopicError("unknown_topic")
    family, sep, rest = topic.partition(":")
    rule = TOPICS.get(family)
    if rule is None or bool(sep) != rule.takes_id or (sep and not re.fullmatch(ID_PATTERN, rest)):
        raise TopicError("unknown_topic")
    return family


def may_subscribe(topic: str, role: str, *, two_step: bool, two_step_required: bool) -> None:
    """Raises TopicError (unknown_topic / forbidden / two_step_required) unless this role may."""
    rule = TOPICS[topic_family(topic)]
    if role not in rule.roles:
        raise TopicError("forbidden")
    if rule.admin_two_step and two_step_required and not two_step:
        raise TopicError("two_step_required")


# ------------------------------------------------------------------ event schemas

class EventData(BaseModel):
    """Base for every event's data: no field may be added that the schema does not declare."""
    model_config = ConfigDict(extra="forbid", frozen=True)


class Empty(EventData):
    pass


class Heartbeat(EventData):
    live: bool  # False while the hub cannot reach PostgreSQL (no new events until it is back)


class SessionEnded(EventData):
    user_id: Id | None = None
    session_hash: Sha256 | None = None


@dataclass(frozen=True)
class EventType:
    name: str
    data: type[EventData]
    topics: tuple[str, ...]  # topic families it may be published on
    stored: bool = True  # False: sent by a hub to its own sockets, never stored (it has no seq)


EVENT_TYPES: dict[str, EventType] = {}


def register(event_type: EventType) -> EventType:
    if not re.fullmatch(r"[a-z_]+(\.[a-z_]+)?", event_type.name):
        raise ValueError(f"bad event type name {event_type.name!r}")
    EVENT_TYPES[event_type.name] = event_type
    return event_type


# The hub's own state, sent to every open socket of one process (docs/REALTIME.md).
register(EventType("system.database_unavailable", Empty, ("system",), stored=False))
register(EventType("system.database_available", Empty, ("system",), stored=False))
register(EventType("system.server_restarting", Empty, ("system",), stored=False))
register(EventType("system.heartbeat", Heartbeat, ("system",), stored=False))
# A session ended (signed out, revoked, password reset, role changed, deactivated): every hub
# re-checks its sockets for that account or session at once. Never forwarded to a client.
register(EventType("session.ended", SessionEnded, ("_internal",)))


class EventRefused(ValueError):
    """An event that does not fit its schema: never stored, never sent."""


@dataclass(frozen=True)
class Event:
    type: str
    topic: str
    data: dict[str, Any]
    claim_id: str | None = None
    job_id: str | None = None
    audience: str | None = None


def build(type: str, topic: str, data: dict[str, Any] | None = None, *, claim_id: str | None = None,
          job_id: str | None = None, audience: str | None = None) -> Event:
    """The event, checked: a registered type, an allowed topic, data that fits its schema, ids that
    are ids, and at most MAX_EVENT_BYTES. Raises EventRefused otherwise."""
    event_type = EVENT_TYPES.get(type)
    if event_type is None:
        raise EventRefused(f"unregistered event type {type!r}")
    try:
        family = topic_family(topic)
    except TopicError:
        raise EventRefused(f"unknown topic {topic!r}") from None
    if family not in event_type.topics:
        raise EventRefused(f"{type} is not published on {family}")
    if TOPICS[family].per_account != (audience is not None):
        raise EventRefused(f"{family} events {'need' if TOPICS[family].per_account else 'take no'} audience")
    for name, value in (("claim_id", claim_id), ("job_id", job_id), ("audience", audience)):
        if value is not None and not (isinstance(value, str) and re.fullmatch(ID_PATTERN, value)):
            raise EventRefused(f"{name} is not an id")
    try:
        checked = event_type.data.model_validate(data or {}).model_dump(mode="json", exclude_none=True)
    except ValidationError as error:
        raise EventRefused(f"{type} data does not fit its schema ({error.error_count()} problems)") from None
    if len(json.dumps(checked, separators=(",", ":"))) > MAX_EVENT_BYTES:
        raise EventRefused(f"{type} data is larger than {MAX_EVENT_BYTES} bytes")
    return Event(type, topic, checked, claim_id, job_id, audience)


def publish(db, type: str, topic: str, data: dict[str, Any] | None = None, **ids: str | None) -> int:
    """Store the event in the caller's transaction and wake every hub at commit (the transactional
    outbox: a change and its event commit together or not at all). Returns its seq.

    The advisory lock makes event commits follow seq order, so a hub that reads "every row after
    the last seq I saw" never skips an event committed late. Keep publishing transactions short."""
    event = build(type, topic, data, **ids)
    if not EVENT_TYPES[type].stored:
        raise EventRefused(f"{type} is sent by a hub to its own sockets, never stored")
    db.advisory_lock("realtime-publish")
    db.execute(
        "INSERT INTO realtime_events (type, topic, claim_id, job_id, audience, data) VALUES (?, ?, ?, ?, ?, ?)",
        (event.type, event.topic, event.claim_id, event.job_id, event.audience, json.dumps(event.data)),
    )
    # Not RETURNING: that would need to read the row back, which only the hub may (migration 0011).
    seq = int(db.one("SELECT currval(pg_get_serial_sequence('app.realtime_events', 'seq'))")[0])
    db.execute("SELECT pg_notify(?, ?)", (NOTIFY_CHANNEL, str(seq)))
    return seq


def publish_now(sql, type: str, topic: str, data: dict[str, Any] | None = None, **ids: str | None) -> int:
    """publish() in a transaction of its own, as the app's own system identity."""
    with acting_as("system", "realtime"):
        with sql.transaction() as db:
            return publish(db, type, topic, data, **ids)


def envelope(seq: int | None, type: str, ts: str, data: dict[str, Any], *, claim_id: str | None = None,
             job_id: str | None = None) -> dict[str, Any]:
    """What a client receives: {seq, type, ts, claim_id?, job_id?, data}."""
    message: dict[str, Any] = {"seq": seq, "type": type, "ts": ts}
    if claim_id is not None:
        message["claim_id"] = claim_id
    if job_id is not None:
        message["job_id"] = job_id
    message["data"] = data
    return message


__all__ = ["EVENT_TYPES", "Event", "EventData", "EventRefused", "EventType", "Id", "Literal", "Sha256", "TOPICS",
           "TopicError", "build", "envelope", "may_subscribe", "publish", "publish_now", "register", "topic_family"]
