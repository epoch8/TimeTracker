"""Text put into every record of a client, so a page can be searched for the records of another one."""

import re
from typing import Set

_MARKER = re.compile(r"ZZ([A-Z]+)-[\w-]+")


def marker(code: str, record: str) -> str:
    """Marker of one record of a client, e.g. ``ZZALFA-project``."""
    return f"ZZ{code}-{record}"


def foreign_markers(text: str, code: str) -> Set[str]:
    """Markers in ``text`` that belong to any client other than ``code``."""
    return {match.group(0) for match in _MARKER.finditer(text) if match.group(1) != code}
