"""The role a source starts with on the desk.

The role gate needs a role for every cited source. For a government host the
answer follows from who publishes the record, so the desk fills it in and the
editor can change it. A host the desk does not know stays unassigned: the role
is then the editor's call, never a guess.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Final
from urllib.parse import urlsplit

GOVERNMENT_SUFFIXES: Final = (".gov", ".mil", ".state.or.us")
#: IMF PortWatch, served from ArcGIS: an intergovernmental body's own data.
OFFICIAL_PREFIXES: Final = (
    "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/",
)
#: Written testimony sits on a government host, but the public wrote it.
PUBLIC_AUTHORED: Final = ("/publictestimonydocument/",)


def default_role(url: str) -> str | None:
    """government_record or official when the publisher settles it, else None."""
    if url.startswith(OFFICIAL_PREFIXES):
        return "official"
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host.endswith(GOVERNMENT_SUFFIXES):
        return None
    if any(marker in parts.path.lower() for marker in PUBLIC_AUTHORED):
        return None
    return "government_record"


def with_defaults(
    saved: Mapping[str, Any] | None, urls: Iterable[tuple[str, str]]
) -> dict[str, str]:
    """The saved roles, plus a default for each (source_id, url) without one."""
    roles = {key: str(value) for key, value in (saved or {}).items() if value}
    for source_id, url in urls:
        if source_id not in roles and (role := default_role(url)):
            roles[source_id] = role
    return roles
