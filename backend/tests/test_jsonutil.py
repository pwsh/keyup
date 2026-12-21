"""app.jsonutil replaced orjson (unpatched heap overflows in orjson.dumps, CVE-2026-111186 and
CVE-2026-120506).  The expected strings below are what orjson 3.13.0 produced for the same
inputs, so responses, export files and desired-state revision hashes keep their bytes.
"""

import enum
import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal

from app import jsonutil


class Kind(enum.StrEnum):
    A = "alpha"


class Plain(enum.Enum):
    B = 2


def test_matches_orjson_for_dates_ids_enums_text_and_non_finite_floats() -> None:
    obj = {
        "when": datetime(2026, 12, 20, 10, 39, 31, 123456, tzinfo=UTC),
        "naive": datetime(2026, 1, 2, 3, 4, 5),
        "cst": datetime(2026, 12, 20, 4, 39, tzinfo=timezone(timedelta(hours=-6))),
        "day": date(2026, 12, 20),
        "t": time(4, 5, 6),
        "id": uuid.UUID("12345678-1234-5678-1234-567812345678"),
        "kind": Kind.A,
        "text": "Café — 🚒",
        "n": [1, 2.5, -0.0, 1e16, True, None],
        "nan": float("nan"),
        "inf": float("-inf"),
    }
    assert jsonutil.dumps(obj, default=str) == (
        b'{"when":"2026-12-20T10:39:31.123456+00:00","naive":"2026-01-02T03:04:05",'
        b'"cst":"2026-12-20T04:39:00-06:00","day":"2026-12-20","t":"04:05:06",'
        b'"id":"12345678-1234-5678-1234-567812345678","kind":"alpha",'
        + '"text":"Café — 🚒",'.encode()
        + b'"n":[1,2.5,-0.0,1e+16,true,null],"nan":null,"inf":null}'
    )


def test_sorted_keys_match_orjson_so_revision_hashes_do_not_change() -> None:
    assert jsonutil.dumps({"z": 1, "a": [3, "x"], "m": {"b": 2, "a": 1}}, sort_keys=True) == (
        b'{"a":[3,"x"],"m":{"a":1,"b":2},"z":1}'
    )
    assert hashlib.sha256(jsonutil.dumps([1055])).hexdigest()[:12] == "5e9d60a4991e"


def test_default_str_covers_what_json_cannot_encode() -> None:
    assert jsonutil.dumps({"amount": Decimal("1.50")}, default=str) == b'{"amount":"1.50"}'


def test_plain_enums_and_dataclasses_encode_as_their_values() -> None:
    @dataclass
    class Point:
        x: int
        at: date

    assert jsonutil.dumps({"p": Point(1, date(2026, 1, 1)), "e": Plain.B}) == (
        b'{"p":{"x":1,"at":"2026-01-01"},"e":2}'
    )


def test_nested_non_finite_floats_become_null_and_the_output_parses() -> None:
    out = jsonutil.dumps({"bins": [[0.5, float("inf")], (float("nan"),)], "ok": 1.0})
    assert out == b'{"bins":[[0.5,null],[null]],"ok":1.0}'
    assert json.loads(out) == {"bins": [[0.5, None], [None]], "ok": 1.0}


def test_an_unknown_type_without_default_is_a_type_error() -> None:
    try:
        jsonutil.dumps({"x": object()})
    except TypeError:
        return
    raise AssertionError("expected TypeError")
