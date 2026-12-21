"""Compact JSON encoding with the standard library, shaped like orjson's output.

keyup used orjson until it had unpatched heap overflows in ``orjson.dumps``
(CVE-2026-111186, CVE-2026-120506; no fixed release).  This keeps the bytes orjson
produced where clients or hashes depend on them: no spaces, UTF-8 rather than ``\\u``
escapes, ISO 8601 dates with a ``T``, UUIDs and enums as their values, dataclasses as
objects, and NaN/Infinity as ``null`` (valid JSON, which a browser's ``JSON.parse``
needs).  Floats use Python's ``repr``, so a tiny exponent reads ``1.5e-07`` where orjson
wrote ``1.5e-7``: the same number either way.
"""

from __future__ import annotations

import dataclasses
import enum
import json
import math
import uuid
from collections.abc import Callable
from datetime import date, datetime, time
from typing import Any

Default = Callable[[Any], Any]


def _native(obj: Any, default: Default | None) -> Any:
    """The types orjson encoded itself, then the caller's ``default``."""
    if isinstance(obj, (datetime, date, time)):
        return obj.isoformat()
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, enum.Enum):
        return obj.value
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj)}
    if default is not None:
        return default(obj)
    raise TypeError(f"Type is not JSON serializable: {type(obj).__name__}")


def _finite(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    return value


def dumps(obj: Any, *, default: Default | None = None, sort_keys: bool = False) -> bytes:
    """``obj`` as compact UTF-8 JSON bytes."""

    def hook(o: Any) -> Any:
        return _native(o, default)

    def encode(value: Any, fallback: Default) -> bytes:
        return json.dumps(
            value,
            default=fallback,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=sort_keys,
            allow_nan=False,
        ).encode()

    try:
        return encode(obj, hook)
    except ValueError as exc:
        # allow_nan=False raises on NaN/Infinity; the rare frame that holds one is walked
        # once more with those replaced by null, as orjson did.
        if "Out of range float" not in str(exc):
            raise
        return encode(_finite(obj), lambda o: _finite(hook(o)))
