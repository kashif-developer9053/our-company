"""Find a business's Instagram profile in links: a URL, or a page's HTML.

Used by the site audit (every hunt already downloads each lead's homepage, and
most business sites link their Instagram in the header or footer), by the
"Find Instagram" backfill for older leads, and by the WhatsApp desk. One
parser, so all three agree on what counts as a profile.
"""

from __future__ import annotations

import re

# Paths under instagram.com that are not somebody's profile.
NOT_PROFILES = {
    "p", "reel", "reels", "explore", "stories", "accounts", "direct", "tv", "about",
    "legal", "developer", "developers", "web", "s", "share", "tags", "embed", "embed.js",
    "instagram", "privacy", "terms", "help", "static", "oauth", "api", "graphql",
    "challenge", "emails", "session", "press", "blog", "download",
}

_URL = re.compile(
    r"^(?:https?://)?(?:[a-z]+\.)?instagram\.com/([A-Za-z0-9._]{1,30})/?(?:[?#].*)?$", re.I)

# In page HTML the link may be plain or JSON-escaped (https:\/\/instagram.com\/x).
_IN_HTML = re.compile(
    r"(?:https?:)?(?:\\?/){2}(?:[a-z]+\.)?instagram\.com(?:\\?/)+([A-Za-z0-9._]{1,30})"
    r"(?=[\\/\"'?#&\s<>)]|$)", re.I)


def _valid(handle: str) -> str:
    handle = (handle or "").strip().strip(".")
    if not handle or handle.lower() in NOT_PROFILES:
        return ""
    if not re.search(r"[A-Za-z]", handle) or handle.lower().endswith((".js", ".php", ".html")):
        return ""
    return handle


def handle_from_url(url: str) -> str:
    """The username in an Instagram profile URL, or "" if it is not one."""
    m = _URL.match((url or "").strip())
    return _valid(m.group(1)) if m else ""


def profile_url(handle: str) -> str:
    return f"https://www.instagram.com/{handle}/"


def instagram_links(html: str, limit: int = 5) -> list[str]:
    """Instagram profile URLs linked from a page, most-linked first."""
    counts: dict[str, int] = {}
    names: dict[str, str] = {}
    for m in _IN_HTML.finditer(html or ""):
        handle = _valid(m.group(1))
        if handle:
            key = handle.lower()
            counts[key] = counts.get(key, 0) + 1
            names.setdefault(key, handle)
    ranked = sorted(counts, key=lambda k: -counts[k])
    return [profile_url(names[k]) for k in ranked[:limit]]
