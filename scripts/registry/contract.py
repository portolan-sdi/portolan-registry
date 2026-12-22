"""The versioned registry contract that registry.portolan-sdi.org publishes.

The git store, exports/catalogs.json, holds the registry state in the shape
that the crawler writes. This module turns that store into the published
shape. The published shape follows the extension schema of one contract
version. `next/` follows the working schema in schema/. The newest release
line has its own tree, which follows the latest released schema of that line.

A release line is the set of versions that are compatible with each other.
From 1.0.0 on, the major version names the line, and the tree is `v1/`.
Before 1.0.0, the minor version names the line, and the tree is `v0.1/`.
This is the rule that Cargo applies to 0.x versions.

The site publishes the newest line only. A breaking release starts a new
line, and the tree of the previous line stops. Every released schema stays
published at its own URL.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterator, Mapping
from datetime import date
from pathlib import Path
from typing import Any

from registry.export import PREFIX
from registry.guides import guide_links

SITE_URL = "https://registry.portolan-sdi.org"

SCHEMA_DIR = Path("schema")
RELEASED_DIR = Path("schemas")
CHANGELOG_PATH = SCHEMA_DIR / "CHANGELOG.md"

# The two schemas of the contract. Both share one version number.
EXTENSION = "extension.json"
COVERAGE = "coverage.json"
SCHEMA_FILES = (EXTENSION, COVERAGE)

NEXT = "next"

Version = tuple[int, int, int]

# (major,) from 1.0.0 on, (0, minor) before it.
Line = tuple[int, ...]

_VERSION_DIR = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")

# Store fields that the published shape renames. The published names carry
# the prefix, because the extension defines them.
ROOT_RENAMES = {"generated": PREFIX + "generated", "count": PREFIX + "count"}


def parse_version(text: str) -> Version:
    """Read "1.2.3" or "v1.2.3" as a version tuple."""
    match = _VERSION_DIR.match(text if text.startswith("v") else f"v{text}")
    if not match:
        raise ValueError(f"not a version: {text!r}")
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def format_version(version: Version) -> str:
    return ".".join(str(part) for part in version)


def released_versions(released_dir: Path = RELEASED_DIR) -> list[Version]:
    """Every released contract version, oldest first."""
    if not released_dir.is_dir():
        return []
    return sorted(
        parse_version(path.name)
        for path in released_dir.iterdir()
        if path.is_dir() and _VERSION_DIR.match(path.name)
    )


def line_of(version: Version) -> Line:
    """The release line of a version. Versions in one line are compatible."""
    return (0, version[1]) if version[0] == 0 else (version[0],)


def line_name(line: Line) -> str:
    """The tree of a release line, such as `v1` or `v0.1`."""
    return "v" + ".".join(str(part) for part in line)


_HEADING = re.compile(r"^## \[(\d+\.\d+\.\d+)\] - (.+?)\s*$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

UNRELEASED = "Unreleased"


def _is_released(label: str, line: str, changelog: Path) -> bool:
    """True for a release date, False for `Unreleased`. Raises ValueError otherwise."""
    if label == UNRELEASED:
        return False
    if _DATE.match(label):
        try:
            date.fromisoformat(label)
        except ValueError:
            pass
        else:
            return True
    raise ValueError(
        f"{changelog}: the heading {line!r} must end in '{UNRELEASED}' or a YYYY-MM-DD date"
    )


def changelog_head(changelog: Path = CHANGELOG_PATH) -> tuple[Version, bool]:
    """The version of the top CHANGELOG heading, and whether it is released.

    Raises ValueError when the file has no `## [X.Y.Z] - ...` heading, or when
    the top heading ends in something other than `Unreleased` or a date.
    """
    for line in changelog.read_text().splitlines():
        match = _HEADING.match(line)
        if match:
            return parse_version(match.group(1)), _is_released(match.group(2), line, changelog)
    raise ValueError(f"{changelog} has no '## [X.Y.Z] - date' heading")


def schema_url(name: str, version: Version | None) -> str:
    """The published URL of one contract schema. None is the `next/` copy."""
    if version is None:
        return f"{SITE_URL}/{NEXT}/schemas/{name}"
    return f"{SITE_URL}/schemas/v{format_version(version)}/{name}"


_RELEASED_URL = f"{SITE_URL}/schemas/v"


def self_pattern(url: str) -> str:
    """The pattern that the schema at `url` sets on a file's schema URL.

    A released schema accepts the URL of every release in its line, so a tool
    that validates with an older release of the line keeps working. The
    `next/` schema accepts only its own URL. The pattern escapes only `.`,
    because an ECMAScript validator rejects an escaped `-` or `/`.
    """
    if not url.startswith(_RELEASED_URL):
        return "^" + url.replace(".", r"\.") + "$"
    version_text, name = url[len(_RELEASED_URL) :].split("/", 1)
    line = [str(part) for part in line_of(parse_version(version_text))]
    version = r"\.".join(line + ["[0-9]+"] * (3 - len(line)))
    return "^" + _RELEASED_URL.replace(".", r"\.") + version + "/" + name.replace(".", r"\.") + "$"


def schema_path(name: str, version: Version | None, *, root: Path = Path(".")) -> Path:
    """Where the repository keeps one contract schema. None is the working copy."""
    if version is None:
        return root / SCHEMA_DIR / name
    return root / RELEASED_DIR / f"v{format_version(version)}" / name


def load_schema(name: str, version: Version | None, *, root: Path = Path(".")) -> dict[str, Any]:
    with open(schema_path(name, version, root=root)) as f:
        schema: dict[str, Any] = json.load(f)
    return schema


def child_links(doc: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """The child links of a registry document, one for each catalog."""
    for link in doc.get("links", []):
        if link.get("rel") == "child":
            yield link


def coverage_href(base_url: str, catalog_id: str) -> str:
    return f"{base_url}coverage/{catalog_id}.json"


def _set_self(doc: Mapping[str, Any], href: str) -> None:
    for link in doc.get("links", []):
        if link.get("rel") in ("root", "self"):
            link["href"] = href


def entry_point(doc: Mapping[str, Any], *, base_url: str) -> dict[str, Any]:
    """The catalog.json of a tree, built from its catalogs.json document.

    STAC clients expect the root of a catalog at this name. The document is
    its own root, and it links to the reader guides.
    """
    entry = copy.deepcopy(dict(doc))
    _set_self(entry, f"{base_url}catalog.json")
    entry["links"].extend(guide_links(base_url))
    return entry


def publish(export: Mapping[str, Any], *, base_url: str, extension_url: str) -> dict[str, Any]:
    """The published registry document, built from the git store.

    `base_url` is the published directory with a trailing slash, for example
    https://registry.portolan-sdi.org/v0.1/. The result has the field set of
    the working schema. Use `project` to cut it to a released field set.
    """
    doc = copy.deepcopy(dict(export))
    for old, new in ROOT_RENAMES.items():
        if old in doc:
            doc[new] = doc.pop(old)
    doc["stac_extensions"] = [extension_url]
    _set_self(doc, f"{base_url}catalogs.json")
    for link in child_links(doc):
        licenses = link.get(PREFIX + "licenses") or {}
        link[PREFIX + "licenses"] = [
            {"id": license_id, "count": count} for license_id, count in sorted(licenses.items())
        ]
        link[PREFIX + "coverage"] = coverage_href(base_url, link[PREFIX + "id"])
    return doc


def declared_fields(extension: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """The registry fields that an extension schema declares.

    Returns the root fields and the child-link fields.
    """
    definitions = extension["definitions"]
    root = set(definitions["root"]["properties"])
    link = {name for name in definitions["link"]["then"]["properties"] if name.startswith(PREFIX)}
    return root, link


# What a tree publishes for a null when its schema does not accept null there.
# A breaking change can then wait on main, and `next/` shows it first.
NULL_BEFORE = {PREFIX + "feature_count": 0}


def project(doc: Mapping[str, Any], extension: Mapping[str, Any]) -> dict[str, Any]:
    """Cut a document to the shape that the extension schema declares.

    Drop each registry field that the schema does not declare, and replace
    each null in NULL_BEFORE that it does not accept.

    An additive release adds fields. `next/` gains a field when it lands on
    main, but a released tree such as `v0.1/` keeps the shape of its latest
    release until the next release in its line.
    Fields outside the registry prefix are STAC fields and stay.
    """
    root_fields, link_fields = declared_fields(extension)
    properties = extension["definitions"]["link"]["then"]["properties"]
    fill = {
        k: v
        for k, v in NULL_BEFORE.items()
        if k in properties and "null" not in properties[k]["type"]
    }
    projected = {k: v for k, v in doc.items() if not k.startswith(PREFIX) or k in root_fields}
    projected["links"] = [
        (
            {
                k: fill[k] if v is None and k in fill else v
                for k, v in link.items()
                if not k.startswith(PREFIX) or k in link_fields
            }
            if link.get("rel") == "child"
            else dict(link)
        )
        for link in doc.get("links", [])
    ]
    return projected


def split_coverage(
    coverage: Mapping[str, Any], *, base_url: str, coverage_schema_url: str
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Split the combined store coverage into an index and one file per catalog."""
    generated = coverage.get("generated")
    files: dict[str, dict[str, Any]] = {}
    entries = []
    for record in coverage.get("catalogs", []):
        catalog_id = record["id"]
        files[catalog_id] = {
            "$schema": coverage_schema_url,
            "generated": generated,
            "id": catalog_id,
            "collection_count": record.get("collection_count", 0),
            "collections": record.get("collections", []),
        }
        entries.append(
            {
                "id": catalog_id,
                "collection_count": record.get("collection_count", 0),
                "href": coverage_href(base_url, catalog_id),
            }
        )
    index = {"$schema": coverage_schema_url, "generated": generated, "catalogs": entries}
    return index, files
