"""Size parsing and formatting. GB/MB/KB are decimal (10^9...), GiB/MiB/KiB are binary (2^30...)."""

import re


UNIT_NOTE = "GB = 10^9 bytes (decimal), GiB = 2^30 bytes (binary)"
_UNITS = {"": 1, "B": 1}
for _i, _p in enumerate("KMGT", start=1):
    _UNITS[_p + "B"] = 1000**_i
    _UNITS[_p + "IB"] = 1024**_i
_PATTERN = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*([A-Za-z]*)\s*$")


def parse_size(text: str) -> int:
    m = _PATTERN.match(text)
    unit = m.group(2).upper() if m else None
    if not m or unit not in _UNITS:
        raise ValueError(f"cannot parse size {text!r}; use bytes, 42GB (decimal) or 42GiB (binary)")
    return round(float(m.group(1)) * _UNITS[unit])


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1000
    raise AssertionError
