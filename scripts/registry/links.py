"""The repository and issue links that a catalog's root declares.

The specification's best practice for a git-backed catalog is a `vcs` link to
the repository and an `issues` link to the issue tracker, both absolute URLs
(portolan-spec, specs/best-practices/git-backed-catalogs.md). This module
reads them. registry.source checks where they lead.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote, urlsplit

# The page of one folder on GitHub (`/tree/<ref>/<path>`) or on GitLab
# (`/-/tree/<ref>/<path>`). A branch name can contain a slash, and the URL
# does not show where the name ends. This pattern takes the first segment. An
# entry that sets `vcs_ref` replaces it.
FOLDER_PAGE = re.compile(r"^(?P<repo>/[^/]+/.+?)(?:/-)?/tree/(?P<ref>[^/]+)(?:/(?P<path>.+?))?/?$")


def is_web_url(href: object) -> bool:
    """True for an absolute http(s) URL that holds no credentials.

    A consumer renders the published href as a link, so a `javascript:` URL
    must not reach the export.
    """
    if not isinstance(href, str):
        return False
    try:
        parts = urlsplit(href)
        return (
            parts.scheme in ("http", "https")
            and bool(parts.hostname)
            and parts.username is None
            and parts.password is None
        )
    except ValueError:
        return False


def _first_href(catalog: Mapping[str, Any], rel: str) -> str | None:
    links = catalog.get("links")
    for link in links if isinstance(links, list) else []:
        if isinstance(link, Mapping) and link.get("rel") == rel and is_web_url(link.get("href")):
            return str(link["href"])
    return None


def split_repository(href: str) -> tuple[str, str | None, str | None]:
    """The repository URL, the ref, and the folder that `href` names."""
    parts = urlsplit(href)
    base = f"{parts.scheme}://{parts.netloc}"
    match = FOLDER_PAGE.match(parts.path)
    if match:
        path = match["path"]
        return base + match["repo"], unquote(match["ref"]), unquote(path) if path else None
    return base + parts.path.rstrip("/"), None, None


def declared_vcs(catalog: Mapping[str, Any]) -> dict[str, Any] | None:
    """The catalog's `vcs` link, with the ref and folder its URL names."""
    href = _first_href(catalog, "vcs")
    if href is None:
        return None
    _, ref, path = split_repository(href)
    vcs: dict[str, Any] = {"href": href}
    if ref:
        vcs["ref"] = ref
    if path:
        vcs["path"] = path
    return {**vcs, "status": None}


def declared_issues(catalog: Mapping[str, Any]) -> dict[str, Any] | None:
    """The catalog's `issues` link."""
    href = _first_href(catalog, "issues")
    return None if href is None else {"href": href, "status": None}
