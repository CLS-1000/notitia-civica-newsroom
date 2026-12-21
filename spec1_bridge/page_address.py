"""One spelling per web page, so the same page is recognised however it was linked.

spec-1 records the same article once per run that sees it, so its records
repeat page addresses many times over. Leads are keyed on the page, not the
spec-1 record: page_address() is that key.

The scheme and host are lowercased, default ports and the fragment are dropped,
a trailing slash is removed from the path (the site root keeps its "/"), and
tracking parameters (utm_*, fbclid, gclid and the like) are removed. Other
query parameters are kept in their order, since they can name a different page.
"""

from __future__ import annotations

from typing import Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_PREFIXES: Final = ("utm_",)
_TRACKING_KEYS: Final = frozenset(
    {"fbclid", "gclid", "dclid", "mc_cid", "mc_eid", "igshid", "ref_src"}
)
_DEFAULT_PORTS: Final = {"http": 80, "https": 443}


def _is_tracking(key: str) -> bool:
    lowered = key.lower()
    return lowered in _TRACKING_KEYS or lowered.startswith(_TRACKING_PREFIXES)


def page_address(url: str) -> str:
    """The page's canonical address, used to tell whether it is already known."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is not None and _DEFAULT_PORTS.get(scheme) != port:
        host = f"{host}:{port}"
    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if not _is_tracking(key)
        ]
    )
    return urlunsplit((scheme, host, path, query, ""))
