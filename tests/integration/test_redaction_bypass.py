"""End-to-end checks that awkward values never switch redaction off (Story 4.75)."""

from __future__ import annotations

import dataclasses
from collections import namedtuple
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from fapilog import LoggerBuilder

pytestmark = pytest.mark.integration


class User(BaseModel):
    name: str = "bob"
    password: str = "NESTEDSECRET"


@dataclasses.dataclass
class Holder:
    user: User


Pair = namedtuple("Pair", ["left", "right"])

_CYCLE: dict[str, Any] = {"password": "NESTEDSECRET"}
_CYCLE["self"] = _CYCLE

AWKWARD: dict[str, Any] = {
    "model": User(),
    "model_in_list": [User()],
    "model_in_dataclass": Holder(user=User()),
    "namedtuple": Pair(User(), 1),
    "decimal": Decimal("1.5"),
    "bytes": b"raw",
    "set": {1},
    "int_key": {1: 2},
    "cycle": _CYCLE,
}


@pytest.mark.parametrize("preset", [None, "production", "hardened"])
@pytest.mark.parametrize("case", sorted(AWKWARD))
@pytest.mark.asyncio
async def test_awkward_values_do_not_disable_redaction(
    case: str,
    preset: str | None,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    builder = LoggerBuilder()
    if preset is not None:
        builder = builder.with_preset(preset)
    logger = (
        builder.with_redaction(
            fields=["password", "account_ref", "value.password", "value.user.password"],
            patterns=[r"data\.value(\..*)?\.password"],
        )
        .add_stdout()
        .build()
    )

    logger.info(
        "m", password="TOPSECRET", account_ref="CUSTOMSECRET", value=AWKWARD[case]
    )
    await logger.stop_and_drain()

    captured = capsys.readouterr()
    files = "".join(p.read_text() for p in tmp_path.rglob("*") if p.is_file())
    output = captured.out + captured.err + files
    assert '"account_ref":"***"' in output
    for secret in ("TOPSECRET", "CUSTOMSECRET", "NESTEDSECRET"):
        assert secret not in output
