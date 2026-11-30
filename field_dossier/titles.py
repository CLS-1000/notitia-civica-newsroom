"""House style for titles: every title an output prints goes in square brackets.

Applied when a page is rendered, never to stored text, so a record's title,
a claim and every hashed field stay exactly as they were sealed.
"""

from __future__ import annotations


def bracket(title: str) -> str:
    """The title in square brackets, once. Empty stays empty."""
    text = title.strip()
    if not text:
        return ""
    if text.startswith("[") and text.endswith("]"):
        return text
    return f"[{text}]"
