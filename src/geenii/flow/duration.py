"""Durations in step configs: seconds, or a number with a unit, e.g. 30s, 5m, 12h, 30d, 2w"""

import re
from typing import Any

_DURATION = re.compile(r"\s*(-?\d+(?:\.\d+)?)\s*([smhdw]?)\s*")
_UNIT_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def to_seconds(value: Any) -> float | None:
    """None stays None; a number or a bare numeric string is seconds"""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    m = _DURATION.fullmatch(str(value))
    if not m:
        raise ValueError(f"Invalid duration '{value}' (e.g. 30s, 5m, 12h, 30d)")
    return float(m.group(1)) * _UNIT_SECONDS[m.group(2)]
