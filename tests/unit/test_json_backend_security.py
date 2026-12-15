"""Regression tests for the JSON backend's handling of hostile event data."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from fapilog.core.serialization import serialize_mapping_to_json_bytes
from fapilog.plugins.redactors import redact_in_order

# Distinct strings with equal hashes in orjson's key cache (CVE-2026-111182).
_SUFFIX = "6162636465666768696a6b6c6d6e6f70"
KEY_A = bytes.fromhex("e8beac3920044b3e2d41412cf481ad9c" + _SUFFIX).decode()
KEY_B = bytes.fromhex("e9beac3920044b3e2c41412cf481ad9c" + _SUFFIX).decode()


class _PassthroughRedactor:
    name = "passthrough"

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def redact(self, event: dict) -> dict:
        return event

    async def health_check(self) -> bool:
        return True


@pytest.mark.asyncio
async def test_redaction_preserves_colliding_keys() -> None:
    event = {"message": "login", "data": {KEY_A: 1, KEY_B: 2}}

    result = await redact_in_order(event, [_PassthroughRedactor()])

    assert result == event
    assert json.loads(serialize_mapping_to_json_bytes(result).data) == event


def test_vulnerable_orjson_is_not_imported() -> None:
    """Upstream orjson has unpatched memory-safety bugs; nothing may load it."""
    code = (
        "import sys, fapilog, fapilog.core.serialization, fapilog.plugins.redactors;"
        "print('orjson' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False"
