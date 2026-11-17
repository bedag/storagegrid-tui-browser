"""Formatting helpers for sizes and quota usage."""

_UNITS = ("KB", "MB", "GB", "TB", "PB")
_UNLIMITED = "unlimited"
_NO_VALUE = "–"


def format_bytes(n: int | None) -> str:
    """Format a byte count in decimal units (1 KB = 1000 B).

    Values below 1000 are shown as whole bytes; larger values use two
    decimal places. ``None`` means no quota and is rendered as "unlimited".
    """
    if n is None:
        return _UNLIMITED
    if n < 1000:
        return f"{n} B"
    value = float(n)
    unit = _UNITS[0]
    for unit in _UNITS:
        value /= 1000
        # Compare the value as displayed: 999.999 KB must become "1.00 MB", not "1000.00 KB".
        if round(value, 2) < 1000 or unit == _UNITS[-1]:
            break
    return f"{value:.2f} {unit}"


def format_percent(used: int, quota: int | None) -> str:
    """Return ``used`` as a whole-number percentage of ``quota``.

    Returns "–" when there is no usable quota (``None`` or zero).
    """
    if not quota:
        return _NO_VALUE
    return f"{round(used * 100 / quota)}%"
