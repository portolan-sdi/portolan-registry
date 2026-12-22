"""The reader guides that each published tree holds beside its catalog.json.

portolan-spec core.md requires a README.md and an AGENTS.md in each catalog.
The text is here and not in Markdown files, because a coding agent would read
an AGENTS.md in this repository as instructions for its own work.

The guides link to the schema for the meaning of each field and do not repeat
it. `problems` finds a guide that no longer matches its tree, and the site
build stops on one.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping

from registry.export import PREFIX
from registry.status import STALE_THRESHOLD_DAYS

README_NAME = "README.md"
AGENTS_NAME = "AGENTS.md"

# The files of each tree. The landing page and the README both list these.
TREE_FILES = {
    "catalog.json": "The entry point for STAC clients.",
    "catalogs.json": "The same child links under the original filename, for tools that already read it.",
    "catalogs.parquet": "The child links as GeoParquet, with one row for each catalog.",
    "coverage/index.json": "An index of the files that list the bounding boxes of each catalog's collections.",
    README_NAME: "This guide.",
    AGENTS_NAME: "A guide for AI agents.",
}

# The schema lists these values without a description. The build compares the
# keys with the schema of each tree.
STATUS = PREFIX + "status"
STATUSES = {
    "valid": "The last check reached the catalog. It can still have validation errors, which `portolan_registry:stac_valid` records.",
    "stale": "The last check failed. The catalog can be offline.",
    "removed": f"The checks failed for {STALE_THRESHOLD_DAYS} days, and the registry stopped its checks. Skip this catalog.",
}

# The files of a tree that has a catalog index. registry.catalog_index imports
# this module through registry.contract, so the names are literals here. The
# build stops when it does not write one of them.
INDEX_FILES = {
    "collections.parquet": "An experimental GeoParquet index with one row for each catalog and collection.",
    "collections.meta.json": "The date, checksum, and covered hosts of the index.",
}

_REPO_URL = "https://github.com/portolan-sdi/portolan-registry"

_README = """# Portolan registry

A STAC catalog of the catalogs in the Portolan registry. Each child link in [`catalog.json`]({base_url}catalog.json) points to one registered catalog.{unreleased}

## Files

{files}
The [schema]({schema_url}) defines the registry fields. For compatibility rules, see the [registry documentation]({repo_url}#consuming-catalog-metadata).

## Provenance

Publishers submit their catalogs to the [registry repository]({repo_url}). The registry reads each catalog's metadata and publishes a summary on its child link. `portolan_registry:generated` in `catalog.json` gives the time of the last update.

## License

The registry uses the [Apache License 2.0]({repo_url}/blob/main/LICENSE). Registered datasets keep their own licenses. Check the license of each catalog before you use it.
"""

_AGENTS = """# Use the Portolan registry

`{base_url}catalog.json` is a STAC Catalog. Each `rel: "child"` link is one registered catalog, hosted outside this registry.{unreleased}

## Choose a catalog before you follow links

The `portolan_registry:*` fields on each child link describe the catalog, so you can filter without a request to every host. `portolan_registry:status` has one of these values:

{statuses}
See the [schema]({schema_url}) for the other fields.

```python
import pystac

registry = pystac.Catalog.from_file("{base_url}catalog.json")
links = [
    link
    for link in registry.get_child_links()
    if link.extra_fields["portolan_registry:status"] == "valid"
]
catalog = links[0].resolve_stac_object(root=registry).target
```

Don't call `registry.walk()` or `registry.get_children()` to search. They request every registered catalog, and one offline host stops them.

## Query without a STAC client

`{base_url}catalogs.parquet` holds the same fields, with one row for each catalog.
{index_section}
## Read a registered catalog

If the catalog has a link with `rel: "agents"`, read that `AGENTS.md` first. It documents the data.
"""

_AGENTS_INDEX = """
To search collections across all catalogs, query `{href}`. In `catalog.json`, find it by `rel: "{rel}"` and `type: "{type}"`. The layout is experimental. Join it to `catalogs.parquet` on `portolan_registry:id`.
"""

_UNRELEASED = " This directory holds unreleased changes, and its format can change without notice."


def guide_links(base_url: str) -> list[dict[str, str]]:
    """The links from catalog.json to its guides, with the relations of core.md."""
    return [
        {
            "rel": rel,
            "href": f"{base_url}{name}",
            "type": "text/markdown",
            "title": title,
        }
        for rel, name, title in (
            ("describedby", README_NAME, "About the Portolan registry"),
            ("agents", AGENTS_NAME, "Guide for AI agents"),
        )
    ]


def render_guides(
    base_url: str,
    *,
    schema_url: str,
    released: bool,
    index_link: Mapping[str, str] | None,
) -> dict[str, str]:
    """The text of each guide by filename.

    `index_link` is the link to the catalog index, or None for a tree without
    one, so that no guide points to a missing file.
    """
    files = TREE_FILES if index_link is None else TREE_FILES | INDEX_FILES
    values = {
        "base_url": base_url,
        "schema_url": schema_url,
        "repo_url": _REPO_URL,
        "unreleased": "" if released else _UNRELEASED,
        "files": "".join(
            f"- [`{name}`]({base_url}{name}): {text}\n" for name, text in files.items()
        ),
        "statuses": "".join(f"- `{value}`: {text}\n" for value, text in STATUSES.items()),
        "index_section": "" if index_link is None else _AGENTS_INDEX.format_map(index_link),
    }
    return {
        README_NAME: _README.format_map(values),
        AGENTS_NAME: _AGENTS.format_map(values),
    }


_FIELD = re.compile(re.escape(PREFIX) + r"\w+")


def problems(
    text: str, *, base_url: str, fields: Collection[str], files: Collection[str]
) -> list[str]:
    """Each registry field and tree file that a guide mentions but its tree lacks.

    `fields` are the fields that the schema of the tree declares. `files` are
    paths relative to `base_url`.
    """
    names = set(_FIELD.findall(text))
    paths = set(re.findall(re.escape(base_url) + r"([\w./-]+)", text))
    return [f"no field {name} in the schema" for name in sorted(names - set(fields))] + [
        f"no file {path} in the tree" for path in sorted(paths - set(files))
    ]
