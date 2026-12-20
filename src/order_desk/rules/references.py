"""Order and request references in a customer's message. Pure functions.

The duplicate rule compares references on a normalised key, upper-case letters and digits
only, so "R-1001", "r1001", "#R-1001" and "R-1001." are one reference. References are found
by a fixed scan of the message text, not only by the model: the model's list is added to
what the scan finds, never trusted instead of it.
"""

import re
from collections.abc import Iterable

# A reference in the common written form: 1 to 5 capital letters, a hyphen, 3 or more
# digits ("SO-2084", "PO-77120").
_WRITTEN = re.compile(r"(?<![A-Za-z0-9])[A-Z]{1,5}-\d{3,}(?![0-9])")
_SEPARATOR = r"[\s\-_#.:/]{0,2}"
# A reference made of digits only is matched only from this many digits, so quantities
# ("1000 pieces") are not read as order numbers.
MIN_DIGITS_ONLY = 5


def reference_key(text: str) -> str:
    """The form references are compared in: upper-case letters and digits only."""
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def _flexible(key: str) -> str:
    """A pattern for `key` that allows the usual separators between letters and digits."""
    parts = re.findall(r"[A-Z]+|[0-9]+", key)
    return _SEPARATOR.join(re.escape(p) for p in parts)


def _prefix_pattern(prefix: str) -> re.Pattern[str] | None:
    """Request ids are the prefix and a number ("R-1001"). The pattern accepts the prefix's
    letters in any case, with or without separators, then at least two digits."""
    key = reference_key(prefix)
    if not key:
        return None
    return re.compile(
        rf"(?<![A-Za-z0-9]){_flexible(key)}{_SEPARATOR}\d{{2,}}(?![0-9])", re.IGNORECASE
    )


def find_references(text: str, prefixes: Iterable[str] = ()) -> list[str]:
    """References written in `text`: the common written form, and request ids with any of
    `prefixes`. Each is returned once (by key), as written, in order of appearance."""
    found: list[tuple[int, str]] = [(m.start(), m.group()) for m in _WRITTEN.finditer(text)]
    for prefix in prefixes:
        pattern = _prefix_pattern(prefix)
        if pattern is not None:
            found.extend((m.start(), m.group()) for m in pattern.finditer(text))
    out: list[str] = []
    seen: set[str] = set()
    for _, raw in sorted(found):
        key = reference_key(raw)
        if key and key not in seen:
            seen.add(key)
            out.append(raw)
    return out


def mentions(text: str, reference: str) -> bool:
    """Whether `text` contains `reference` (case and the usual separators ignored).

    Used for references the order desk already knows, such as the ERP order numbers of the
    same customer's earlier orders. A digits-only reference shorter than MIN_DIGITS_ONLY is
    never matched, since it cannot be told apart from a quantity.
    """
    key = reference_key(reference)
    if not key or (key.isdigit() and len(key) < MIN_DIGITS_ONLY):
        return False
    pattern = rf"(?<![A-Za-z0-9]){_flexible(key)}(?![A-Za-z0-9])"
    return re.search(pattern, text or "", re.IGNORECASE) is not None
