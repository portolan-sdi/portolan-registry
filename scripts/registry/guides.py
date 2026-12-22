"""The reader guides that each published tree holds beside its catalog.json.

portolan-spec core.md requires a README.md and an AGENTS.md in each catalog.
The text is here and not in Markdown files, because a coding agent would read
an AGENTS.md in this repository as instructions for its own work.
"""

from __future__ import annotations

README_NAME = "README.md"
AGENTS_NAME = "AGENTS.md"

_REPO_URL = "https://github.com/portolan-sdi/portolan-registry"

_README = """# Portolan registry

A STAC catalog of the catalogs in the Portolan registry. Each child link in [`catalog.json`]({base_url}catalog.json) points to a catalog that its publisher hosts. {stability}

## Files

- [`catalog.json`]({base_url}catalog.json): The entry point for STAC clients.
- [`catalogs.json`]({base_url}catalogs.json): The same child links under the original filename, for tools that already read it.
- [`catalogs.parquet`]({base_url}catalogs.parquet): The child links as GeoParquet, with one row for each catalog.
- [`coverage/index.json`]({base_url}coverage/index.json): An index of the files that list the bounding boxes of each catalog's collections.
{index_file}
For field definitions and compatibility rules, see the [registry documentation]({repo_url}#consuming-catalog-metadata).

## Provenance

Publishers submit their catalogs to the [registry repository]({repo_url}). The registry reads each catalog's metadata and publishes a summary on its child link. `portolan_registry:generated` in `catalog.json` gives the time of the last update.

## License

The registry uses the [Apache License 2.0]({repo_url}/blob/main/LICENSE). Registered datasets keep their own licenses. Check the license of each catalog before you use it.
"""

_README_INDEX = (
    "- [`{name}`]({base_url}{name}): An experimental GeoParquet index with one row "
    "for each catalog and collection.\n"
)

_AGENTS = """# Use the Portolan registry

`{base_url}catalog.json` is a STAC Catalog. Each `rel: "child"` link is one registered catalog on its publisher's own host. {stability}

## Choose a catalog before you follow links

The `portolan_registry:*` fields on each child link describe the catalog, so you can filter without a request to every host:

- `portolan_registry:status`: Skip `removed` catalogs. A `stale` catalog failed its last check and can be offline.
- `portolan_registry:deprecated`: When `true`, `portolan_registry:superseded_by` can give the replacement.
- `portolan_registry:kind`: `official`, `mirror`, or null when the registry can't tell.
- `portolan_registry:licenses`: The number of collections under each license.
- `bbox`: The extent of the catalog. It's absent when the registry doesn't know the extent.
- `portolan_registry:coverage`: The URL of the bounding boxes of the catalog's collections.

A null count means that the registry didn't measure it. It doesn't mean zero.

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

Read the `AGENTS.md` that the catalog links to with `rel: "agents"`. Its publisher documents the data there.
"""

_AGENTS_INDEX = """
To search collections across all catalogs, query `{base_url}{name}`. In `catalog.json`, find it by `rel: "data"` and `type: "application/vnd.apache.parquet"`. The layout is experimental. Join it to `catalogs.parquet` on `portolan_registry:id`.
"""

_RELEASED = "Compatible releases only add fields to this directory."
_UNRELEASED = "This directory holds unreleased changes, and its format can change without notice."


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


def render_guides(base_url: str, *, released: bool, index_name: str | None) -> dict[str, str]:
    """The text of each guide by filename.

    `index_name` is None for a tree without a catalog index, so that no guide
    points to a missing file.
    """
    stability = _RELEASED if released else _UNRELEASED

    def index_text(template: str) -> str:
        return template.format(base_url=base_url, name=index_name) if index_name else ""

    return {
        README_NAME: _README.format(
            base_url=base_url,
            repo_url=_REPO_URL,
            stability=stability,
            index_file=index_text(_README_INDEX),
        ),
        AGENTS_NAME: _AGENTS.format(
            base_url=base_url,
            stability=stability,
            index_section=index_text(_AGENTS_INDEX),
        ),
    }
