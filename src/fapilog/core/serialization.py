"""
Zero-copy-oriented serialization utilities for core pipeline.

This module provides JSON serialization optimized for the fapilog logging
pipeline, minimizing copies by using meteorjson and exposing bytes directly.
Callers can create memoryviews over the returned bytes to avoid further copying.

Key functions:
- serialize_envelope(): Schema-versioned envelope serialization (v1.1 schema)
- serialize_mapping_to_json_bytes(): Generic JSON serialization
- ensure_rfc3339_utc(): Timestamp normalization

After Stories 1.26/1.27/1.28 (v1.1 schema alignment):
- build_envelope() produces events with context/diagnostics/data fields
- serialize_envelope() trusts this upstream schema compliance
- Serialization failures only occur for non-JSON-serializable objects
- The fallback path is now truly exceptional, not the normal path
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime, time, timezone
from enum import Enum
from math import isfinite
from typing import (
    Any,
    Callable,
    Iterable,
    Mapping,
    Protocol,
    Sequence,
    runtime_checkable,
)
from uuid import UUID

import meteorjson

from .errors import (
    ErrorCategory,
    ErrorSeverity,
    FapilogError,
    create_error_context,
)


@runtime_checkable
class MappingLike(Protocol):
    def items(self) -> Any:  # pragma: no cover - structural protocol
        ...


def _dump_model(obj: Any) -> Any:
    """Expand a Pydantic-style model the way it appears in log output."""
    return obj.model_dump(exclude_none=True)


def _default(obj: Any) -> Any:
    """Default serializer hook for unsupported types.

    Keep minimal; prefer upstream objects to be plain JSON types already.
    """
    if hasattr(obj, "model_dump"):
        return _dump_model(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


# -----------------------------
# Event copying
# -----------------------------
# Written in place of values that cannot be copied, so that content redactors
# never saw does not reach a sink.
CYCLE_MARKER = "[REDACTED:CYCLE]"
MAX_DEPTH_MARKER = "[REDACTED:MAX_DEPTH]"
UNREADABLE_MARKER = "[REDACTED:UNREADABLE]"

# Immutable values that are already plain JSON data
_PLAIN_SCALARS = frozenset({str, int, bool, type(None)})

# Cycles are only looked for below this depth, which keeps ordinary events fast.
_FAST_COPY_DEPTH = 16
# The JSON encoder rejects anything nested deeper than about 254 levels,
# including the two levels added by the envelope.
_MAX_COPY_DEPTH = 250


class _TooDeepError(Exception):
    """Raised when an event needs the slower, cycle-aware copy."""


def copy_event(event: Mapping[str, Any]) -> dict[str, Any]:
    """Deep-copy an event into plain data that redactors can traverse.

    Structured values are expanded by the same rules the serializer uses.
    Anything the serializer would expand but this function left alone would be
    invisible to redactors and still reach the sink, so the two must agree.

    Values JSON cannot represent, such as ``Decimal`` or ``bytes``, are kept as
    they are. They must not stop the rest of the event from being redacted.
    """
    try:
        result = _copy_item(event, 0, None)
    except _TooDeepError:
        result = _copy_item(event, 0, set())
    if not isinstance(result, dict):
        raise TypeError("event must be a mapping")
    return result


# dict.copy() and list slicing below are atomic, so a caller that keeps mutating
# a logged container cannot break the iteration. Replacing the value of an
# existing key while iterating is safe. The two fast functions repeat the same
# dispatch inline because a call per value is most of the cost of a copy.


def _copy_dict(value: dict[Any, Any], depth: int) -> dict[Any, Any]:
    if depth >= _FAST_COPY_DEPTH:
        raise _TooDeepError
    out = value.copy()
    for key, item in out.items():
        cls = type(item)
        if cls in _PLAIN_SCALARS:
            continue
        if cls is dict:
            out[key] = _copy_dict(item, depth + 1)
        elif cls is list:
            out[key] = _copy_list(item, depth + 1)
        elif cls is not float or not isfinite(item):
            out[key] = _copy_item(item, depth + 1, None)
    return out


def _copy_list(value: list[Any], depth: int) -> list[Any]:
    if depth >= _FAST_COPY_DEPTH:
        raise _TooDeepError
    out = value[:]
    for index, item in enumerate(out):
        cls = type(item)
        if cls in _PLAIN_SCALARS:
            continue
        if cls is dict:
            out[index] = _copy_dict(item, depth + 1)
        elif cls is list:
            out[index] = _copy_list(item, depth + 1)
        elif cls is not float or not isfinite(item):
            out[index] = _copy_item(item, depth + 1, None)
    return out


def _copy_item(value: Any, depth: int, ancestors: set[int] | None) -> Any:
    """Copy a value of any type. ``ancestors`` is None on the fast path."""
    cls = type(value)
    if cls in _PLAIN_SCALARS:
        return value
    if cls is float:
        return value if isfinite(value) else None

    out: Any
    if cls is dict or cls is list:
        if ancestors is None:
            return (_copy_dict if cls is dict else _copy_list)(value, depth)
        out = value.copy()
    else:
        if isinstance(value, (datetime, date, time)):
            return value.isoformat()
        if isinstance(value, UUID):
            return str(value)
        try:
            out = _expand(value)
        except Exception:
            # Runs caller code such as model_dump(). Do not log the error: its
            # text may quote the data that could not be redacted.
            return UNREADABLE_MARKER
        if out is value:
            return value
        # Expanded values count as one level deeper, so that objects which keep
        # expanding into other objects still reach the depth limit.
        if ancestors is None:
            if depth >= _FAST_COPY_DEPTH:
                raise _TooDeepError
            return _copy_item(out, depth + 1, None)

    if id(value) in ancestors:
        return CYCLE_MARKER
    if depth >= _MAX_COPY_DEPTH:
        return MAX_DEPTH_MARKER
    ancestors.add(id(value))
    if cls is dict:
        for key, item in out.items():
            out[key] = _copy_item(item, depth + 1, ancestors)
    elif cls is list:
        for index, item in enumerate(out):
            out[index] = _copy_item(item, depth + 1, ancestors)
    else:
        out = _copy_item(out, depth + 1, ancestors)
    ancestors.discard(id(value))
    return out


def _expand(value: Any) -> Any:
    """Return the plain form of a structured value, or ``value`` itself."""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, (tuple, list)):
        return list(value)
    if isinstance(value, Mapping):
        return dict(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: getattr(value, f.name)
            for f in fields(value)
            if not f.name.startswith("_")
        }
    if hasattr(value, "model_dump"):
        return _dump_model(value)
    return value


@dataclass
class SerializedView:
    """A lightweight container exposing zero-copy friendly views."""

    data: bytes

    @property
    def view(self) -> memoryview:
        return memoryview(self.data)

    def __bytes__(self) -> bytes:  # convenience
        return self.data


@dataclass
class SegmentedSerialized:
    """Zero-copy friendly segmented representation of serialized data.

    Holds multiple memoryview segments that together form a single logical
    payload. Useful for conversions like appending a newline without copying
    the original buffer.
    """

    segments: Sequence[memoryview]

    @property
    def total_length(self) -> int:
        return sum(len(s) for s in self.segments)

    def iter_memoryviews(self) -> Iterable[memoryview]:
        return iter(self.segments)

    def to_bytes(self) -> bytes:
        # Explicit copy when a contiguous buffer is needed by a caller
        return b"".join(bytes(s) for s in self.segments)


def serialize_mapping_to_json_bytes(
    payload: Mapping[str, Any] | MappingLike,
    *,
    on_memory_usage_bytes: Callable[[int], None] | None = None,
) -> SerializedView:
    """Serialize mapping to JSON bytes using meteorjson without intermediate str.

    Returns a `SerializedView` exposing a memoryview to avoid copying when
    writing to files or sockets.
    """
    try:
        data = meteorjson.dumps(
            payload,
            default=_default,
            option=meteorjson.OPT_SORT_KEYS,
        )
    except TypeError as e:
        context = create_error_context(
            ErrorCategory.SERIALIZATION,
            ErrorSeverity.HIGH,
        )
        raise FapilogError(
            "Serialization failed",
            category=ErrorCategory.SERIALIZATION,
            error_context=context,
            cause=e,
        ) from e
    if on_memory_usage_bytes is not None:
        try:
            on_memory_usage_bytes(len(data))
        except Exception:
            # Metrics callbacks must never break serialization
            pass
    return SerializedView(data=data)


def serialize_protobuf_like(obj: Any) -> SerializedView:
    """Serialize a protobuf-like message to bytes without extra copies.

    Supports objects implementing `SerializeToString()` or `to_bytes()`.
    Falls back to raw bytes if `obj` is already bytes-like.
    """
    try:
        if hasattr(obj, "SerializeToString") and callable(obj.SerializeToString):
            data = obj.SerializeToString()
        elif hasattr(obj, "to_bytes") and callable(obj.to_bytes):
            data = obj.to_bytes()
        elif isinstance(obj, (bytes, bytearray, memoryview)):
            data = bytes(obj)
        else:
            raise TypeError("Object does not support protobuf-like serialization")
        return SerializedView(data=data)
    except Exception as e:  # Defensive error wrapping
        context = create_error_context(ErrorCategory.SERIALIZATION, ErrorSeverity.HIGH)
        raise FapilogError(
            "Protobuf-like serialization failed",
            category=ErrorCategory.SERIALIZATION,
            error_context=context,
            cause=e,
        ) from e


def convert_json_bytes_to_jsonl(view: SerializedView) -> SegmentedSerialized:
    """Convert JSON bytes to JSONL (append newline) without copying payload.

    Returns a segmented payload with the original JSON bytes and a newline.
    """
    return SegmentedSerialized(segments=(view.view, memoryview(b"\n")))


def serialize_custom_fapilog_v1(
    payload: Mapping[str, Any] | MappingLike,
) -> SerializedView:
    """Serialize mapping to a simple custom framed format.

    Format: 4-byte big-endian length prefix of the JSON payload,
    followed by the JSON bytes. This entails a single allocation
    for (4 + len(json)).
    """
    json_view = serialize_mapping_to_json_bytes(payload)
    json_bytes = bytes(json_view.data)  # one contiguous buffer already
    length = len(json_bytes)
    header = length.to_bytes(4, byteorder="big", signed=False)
    framed = header + json_bytes
    return SerializedView(data=framed)


# -----------------------------
# Envelope Serialization (v1.0)
# -----------------------------
_RFC3339_UTC_REGEX = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?Z$")


def ensure_rfc3339_utc(ts: float | str) -> str:
    """Normalize a timestamp to RFC3339 UTC with 'Z' suffix and millisecond precision.

    Accepts a POSIX seconds float or an existing RFC3339 string. Raises on invalid input.
    """
    if isinstance(ts, (int, float)):
        dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        # Millisecond precision for stability
        s = dt.isoformat(timespec="milliseconds")
        return s.replace("+00:00", "Z")
    if isinstance(ts, str):
        # If already RFC3339 UTC with 'Z', accept; if not, try parsing
        if _RFC3339_UTC_REGEX.match(ts):
            return ts
        # Best-effort: attempt to parse common ISO forms and coerce to UTC Z
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            s = dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
            if _RFC3339_UTC_REGEX.match(s):
                return s
        except Exception:
            pass
    raise TypeError("timestamp must be float seconds or RFC3339 string (UTC)")


def serialize_envelope(log: Mapping[str, Any]) -> SerializedView:
    """Build a schema-versioned envelope {"schema_version":"1.1","log":{...}}.

    After Stories 1.26/1.27, the pipeline produces log events in the v1.1
    canonical schema from build_envelope() + enrichers. This function trusts
    that upstream provides the correct structure and only fails for truly
    unserializable data (non-JSON-serializable objects).

    The v1.1 schema organizes fields into semantic groupings:
    - context: Request/trace identifiers (correlation_id, request_id, etc.)
    - diagnostics: Runtime/operational data (exception info, etc.)
    - data: User-provided structured data

    Required keys in log: timestamp, level, message.
    - timestamp may be float seconds or RFC3339 string; normalized to RFC3339 UTC Z.

    Optional keys with defaults:
    - context: {} (request/trace context from enrichers)
    - diagnostics: {} (runtime info like exceptions)
    - data: {} (user-provided structured data)
    - tags: list[str]
    - logger: str

    Raises:
        ValueError: If timestamp, level, or message are missing.
        FapilogError: If the payload contains non-JSON-serializable objects.
    """
    # Validate required fields (minimal validation - trust upstream schema)
    if "timestamp" not in log or "level" not in log or "message" not in log:
        raise ValueError("missing required fields in log payload")

    # Normalize timestamp
    ts = ensure_rfc3339_utc(log["timestamp"])

    # Get context/diagnostics/data with defaults (trust upstream provides mappings)
    context = log.get("context")
    diagnostics = log.get("diagnostics")
    data = log.get("data")

    # Construct normalized log object
    norm_log: dict[str, Any] = {
        "timestamp": ts,
        "level": str(log["level"]),
        "message": str(log["message"]),
        "context": dict(context) if isinstance(context, Mapping) else {},
        "diagnostics": dict(diagnostics) if isinstance(diagnostics, Mapping) else {},
        "data": dict(data) if isinstance(data, Mapping) else {},
    }

    # Copy optional known fields when present
    for key in ("tags", "logger"):
        if key in log:
            norm_log[key] = log[key]

    envelope = {"schema_version": "1.1", "log": norm_log}
    return serialize_mapping_to_json_bytes(envelope)
