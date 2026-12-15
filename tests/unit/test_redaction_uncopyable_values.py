"""Event copying and failure handling in the redaction stage (Story 4.75)."""

from __future__ import annotations

import dataclasses
import enum
import json
import math
import uuid
from collections import OrderedDict, namedtuple
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import MappingProxyType
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel, RootModel

from fapilog.core.envelope import build_envelope
from fapilog.core.serialization import copy_event, serialize_envelope
from fapilog.core.worker import LoggerWorker
from fapilog.plugins.redactors import redact_in_order
from fapilog.plugins.redactors.field_blocker import FieldBlockerRedactor


class Color(enum.Enum):
    RED = "red"


class Level(str, enum.Enum):
    HIGH = "high"


class Text(str):
    pass


class Model(BaseModel):
    x: int = 1
    missing: int | None = None
    when: datetime = datetime(2026, 1, 1)


class Items(RootModel[list[int]]):
    pass


@dataclasses.dataclass
class Point:
    b: int = 1
    a: int = 2
    _private: str = "hidden"


@dataclasses.dataclass
class Slotted:
    __slots__ = ("z",)
    z: Any


Pair = namedtuple("Pair", ["left", "right"])

SERIALIZABLE: dict[str, Any] = {
    "nested": {"b": [1, {"c": None}], "a": True},
    "tuple": (1, (2, 3)),
    "ordered": OrderedDict(b=1, a=2),
    "model": Model(x=3),
    "root_model": Items([1, 2]),
    "dataclass": Point(),
    "slotted": Slotted(z=Model()),
    "enum": Color.RED,
    "str_enum": Level.HIGH,
    "str_subclass": Text("x"),
    "uuid": uuid.UUID(int=1),
    "date": date(2026, 1, 1),
    "time": time(1, 2, 3, 4),
    "naive": datetime(2026, 1, 1, 1, 2, 3, 4),
    "utc": datetime(2026, 1, 1, tzinfo=timezone.utc),
    "offset": datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=-5, minutes=-30))),
    "nan": math.nan,
    "inf": -math.inf,
    "floats": [1.5, 1e16, 1e-7, -0.0],
    "ints": [2**63, -(2**63)],
}


class FailingRedactor:
    name = "failing"

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def health_check(self) -> bool:
        return True

    async def redact(self, event: dict) -> dict:
        event["data"]["nested"]["password"] = "partial"
        raise RuntimeError("boom")


def _worker(fail_mode: Any, written: list[dict[str, Any]]) -> LoggerWorker:
    async def write(entry: dict[str, Any]) -> None:
        written.append(entry)

    return LoggerWorker(
        queue=MagicMock(),
        batch_max_size=10,
        batch_timeout_seconds=1.0,
        sink_write=write,
        sink_write_serialized=None,
        enrichers_getter=lambda: [],
        redactors_getter=lambda: [FailingRedactor()],
        metrics=None,
        serialize_in_flush=False,
        strict_envelope_mode_provider=lambda: False,
        stop_flag=lambda: False,
        drained_event=None,
        flush_event=None,
        flush_done_event=None,
        emit_enricher_diagnostics=False,
        emit_redactor_diagnostics=False,
        counters={"processed": 0, "dropped": 0},
        redaction_fail_mode=fail_mode,
    )


@pytest.mark.parametrize("name", sorted(SERIALIZABLE))
def test_copy_does_not_change_serialized_output(name: str) -> None:
    """Contract: what redactors see is exactly what the serializer writes."""
    event = build_envelope(
        level="INFO", message="m", extra={"value": SERIALIZABLE[name]}
    )

    copied = copy_event(event)

    # Compare content: copying turns a dataclass into a dict, whose keys the
    # serializer sorts.
    assert json.loads(serialize_envelope(copied).data) == json.loads(
        serialize_envelope(event).data
    )


@pytest.mark.parametrize("name", sorted(SERIALIZABLE))
def test_copy_is_plain_json_data(name: str) -> None:
    """Sinks that take dicts rely on getting only JSON types after redaction."""
    copied = copy_event({"value": SERIALIZABLE[name]})

    assert json.loads(json.dumps(copied, allow_nan=False)) == copied


def test_copy_shares_no_containers_with_input() -> None:
    event = {"a": {"b": [1, {"c": 2}]}}

    copied = copy_event(event)
    copied["a"]["b"][1]["c"] = 99
    copied["a"]["b"].append(3)

    assert event == {"a": {"b": [1, {"c": 2}]}}


def test_copy_keeps_unserializable_scalars() -> None:
    event = {"d": Decimal("1.5"), "b": b"x", "s": {1}, "k": {1: 2}}

    assert copy_event(event) == event


def test_copy_exposes_containers_hidden_in_unserializable_types() -> None:
    event = {"p": Pair({"password": "s"}, 1), "m": MappingProxyType({"password": "s"})}

    assert copy_event(event) == {
        "p": [{"password": "s"}, 1],
        "m": {"password": "s"},
    }


def test_copy_replaces_branching_cycles_without_expanding_them() -> None:
    cycle: list[Any] = ["keep"]
    cycle.extend([cycle, cycle])

    copied = copy_event({"a": cycle})

    assert copied == {"a": ["keep", "[REDACTED:CYCLE]", "[REDACTED:CYCLE]"]}


def test_copy_keeps_shared_references_that_are_not_cycles() -> None:
    shared = {"x": 1}
    deep: Any = [shared, shared]
    for _ in range(30):
        deep = [deep]

    assert copy_event({"a": deep}) == {"a": deep}


def test_copy_bounds_depth() -> None:
    deep: Any = "SECRET"
    for _ in range(5000):
        deep = [deep]

    text = json.dumps(copy_event({"a": deep}))

    assert "[REDACTED:MAX_DEPTH]" in text
    assert "SECRET" not in text


def test_copy_replaces_objects_that_cannot_be_read() -> None:
    class Broken:
        def model_dump(self, **_: Any) -> Any:
            raise RuntimeError("SECRET")

    assert copy_event({"a": Broken(), "b": 1}) == {
        "a": "[REDACTED:UNREADABLE]",
        "b": 1,
    }


@pytest.mark.parametrize("wrappers", [0, 30], ids=["fast_path", "cycle_aware_path"])
@pytest.mark.parametrize("kind", ["dict", "list"])
def test_copy_tolerates_mutation_while_copying(kind: str, wrappers: int) -> None:
    """The caller may keep changing a logged container while it is copied.

    The change is made from inside the copy, not from a second thread. A busy
    thread made this test take hours when coverage was on, and could also miss
    the moment that matters.
    """
    live: Any = {} if kind == "dict" else []

    class Grows:
        def model_dump(self, **_: Any) -> Any:
            if kind == "dict":
                live[f"late{len(live)}"] = "late"
            else:
                live.append("late")
            return "copied"

    if kind == "dict":
        live.update(a=Grows(), b=1)
    else:
        live.extend([Grows(), 1])
    event: Any = live
    for _ in range(wrappers):
        event = [event]

    copied: Any = copy_event({"data": event})["data"]
    for _ in range(wrappers):
        copied = copied[0]

    assert copied == ({"a": "copied", "b": 1} if kind == "dict" else ["copied", 1])
    assert "late" in (live.values() if kind == "dict" else live)


@pytest.mark.asyncio
async def test_failing_redactor_drops_event_in_closed_mode() -> None:
    written: list[dict[str, Any]] = []
    worker = _worker("closed", written)
    event = build_envelope(
        level="INFO", message="m", extra={"nested": {"password": "s"}}
    )

    await worker._flush_batch([dict(event)])

    assert written == []
    assert worker._counters["dropped"] == 1


@pytest.mark.parametrize("mode", ["warn", "open"])
@pytest.mark.asyncio
async def test_failing_redactor_keeps_last_good_snapshot(mode: str) -> None:
    written: list[dict[str, Any]] = []
    worker = _worker(mode, written)
    event = build_envelope(
        level="INFO", message="m", extra={"nested": {"password": "s"}}
    )

    await worker._flush_batch([dict(event)])

    assert written[0]["data"]["nested"] == {"password": "s"}


@pytest.mark.asyncio
async def test_field_blocker_handles_non_string_keys() -> None:
    blocker = FieldBlockerRedactor(config={"blocked_fields": ["payload"]})

    result = await redact_in_order({"m": {1: 2}, "payload": "SECRET"}, [blocker])

    assert result == {"m": {1: 2}, "payload": "[REDACTED:HIGH_RISK_FIELD]"}
