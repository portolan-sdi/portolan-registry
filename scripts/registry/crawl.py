"""Walk a Portolan catalog and aggregate what the registry publishes.

Structure the crawler assumes, per portolan-spec v0.1.2: the root of every
catalog is a STAC Catalog at `catalog.json`; catalogs nest arbitrarily deep
via `child` links; collections never nest. Catalogs carry no extent of their
own, so a catalog-level bbox exists only because the registry computes it by
unioning the collections beneath.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import chain
from typing import Any, TypedDict
from urllib.parse import urlsplit

from registry.bbox import collection_bbox, union_bboxes
from registry.fetch import Fetcher, resolve_url
from registry.links import declared_issues, declared_vcs
from registry.logo import catalog_logo
from registry.provenance import catalog_kind, collection_kind, parties
from registry.report import log
from registry.status import parse_timestamp

# The Portolan profile defines no fields, so the versioned schema URI in
# `stac_extensions` is the only signal of which specification version an object
# claims (portolan-spec, stac/README.md).
# Three components today, but the URI is the org's to change. Accept any
# dotted form so a future v0.2 reads as a declaration rather than as silence.
PORTOLAN_SCHEMA = re.compile(
    r"^https://schemas\.portolan-sdi\.org/portolan/v(\d+(?:\.\d+)*)/schema\.json$"
)

# An RFC 3339 date-time with a time zone, the form STAC requires of a temporal
# interval. The export schema asserts `format: date-time`, so a value outside
# this form must not reach the export. This pattern accepts a subset of what
# ajv-formats accepts.
RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")


def declared_version(obj: Mapping[str, Any]) -> str | None:
    """The Portolan specification version an object claims, or None."""
    for uri in obj.get("stac_extensions") or []:
        match = PORTOLAN_SCHEMA.match(uri) if isinstance(uri, str) else None
        if match:
            return match.group(1)
    return None


def _declared_interval(collection: Mapping[str, Any]) -> Any:
    """The first temporal interval as the collection wrote it, unchecked."""
    extent = collection.get("extent") or {}
    intervals = (extent.get("temporal") or {}).get("interval") or []
    return intervals[0] if intervals else None


def temporal_interval(collection: Mapping[str, Any]) -> list[str | None] | None:
    """The first temporal interval a collection declares, or None.

    STAC makes the first interval the overall extent. A null endpoint is an
    open end and stays null. The whole interval is None when an endpoint is
    not an RFC 3339 date-time, because a guess at one end would misstate it.

    [null, null] is also None. STAC permits it as an interval open at both
    ends, but most registered catalogs write it on collections whose period
    is unknown. As an open interval it would erase the dates that the other
    collections in the same catalog declare.
    """
    first = _declared_interval(collection)
    if not isinstance(first, list) or len(first) != 2 or first == [None, None]:
        return None
    for value in first:
        if value is None:
            continue
        if not isinstance(value, str) or not RFC3339.match(value) or not parse_timestamp(value):
            return None
    return list(first)


def _merge_intervals(intervals: list[list[str | None]]) -> list[str | None] | None:
    """The earliest start and the latest end, or None for no interval.

    An open end on any interval leaves that end of the result open, since the
    union of an open interval with a closed one is open. Values are compared
    as instants, so offsets order correctly. Each endpoint keeps the string
    its collection declared.
    """
    if not intervals:
        return None
    starts = [t[0] for t in intervals]
    ends = [t[1] for t in intervals]
    return [
        None if None in starts else min(starts, key=_instant),
        None if None in ends else max(ends, key=_instant),
    ]


def _instant(value: str | None) -> datetime:
    # temporal_interval admits only values that parse.
    parsed = parse_timestamp(value)
    if parsed is None:
        raise ValueError(f"unparsable temporal endpoint: {value!r}")
    return parsed


def _count(value: Any) -> int | None:
    """`value` if it is a count, else None. An item can hold any JSON."""
    is_count = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return value if is_count else None


def asset_sizes(url: str, doc: Mapping[str, Any]) -> dict[str, int | None]:
    """Asset URL -> `file:size`, or None when the asset declares no size."""
    assets = doc.get("assets")
    sizes: dict[str, int | None] = {}
    for asset in assets.values() if isinstance(assets, dict) else ():
        if not isinstance(asset, dict) or not isinstance(asset.get("href"), str):
            continue
        href = asset["href"]
        try:
            href = resolve_url(url, href)
        except ValueError:  # Not a URL, such as "//[x". The size still counts.
            pass
        size = _count(asset.get("file:size"))
        if size is not None or href not in sizes:
            sizes[href] = size
    return sizes


def _links_to_markdown_file(obj: Mapping[str, Any], rel: str, filename: str) -> bool:
    """True when `obj` links `filename` under `rel` as Markdown.

    PORTO-CORE-061 and PORTO-CORE-062 each name a relation, a media type, and
    a file. All three must agree. A link that omits `type: text/markdown`
    satisfies neither requirement, and neither does a link that points the
    relation at some other document.

    The file is read from the last path segment, so a catalog may host the
    document anywhere. Query and fragment are dropped first. The relation may
    repeat: a catalog can point `describedby` at a data dictionary next to its
    README, so one conforming link is enough.
    """
    for link in obj.get("links") or []:
        if link.get("rel") != rel or link.get("type") != "text/markdown":
            continue
        href = link.get("href")
        if isinstance(href, str) and urlsplit(href).path.rsplit("/", 1)[-1] == filename:
            return True
    return False


def _mirrored_items(collection: Mapping[str, Any]) -> tuple[bool, int | None]:
    """Whether a collection publishes an item mirror, and the row count it declares.

    An item mirror is a Parquet copy of the items with one row per item
    (portolan-spec formats.md, Item mirror). Its `table:row_count` is a total
    the crawler can use without a read of the file. The count is None when no
    mirror declares one.
    """
    mirrors = [
        asset
        for asset in (collection.get("assets") or {}).values()
        if isinstance(asset, dict) and "collection-mirror" in (asset.get("roles") or [])
    ]
    for asset in mirrors:
        rows = asset.get("table:row_count")
        if isinstance(rows, int) and rows >= 0:
            return True, rows
    return bool(mirrors), None


@dataclass
class CollectionSummary:
    """One collection's contribution to its catalog's totals.

    Retained per collection rather than folded straight into scalars. The
    registry is the intended prototype site for a catalog-wide
    stac-geoparquet collection index (portolan-spec#44), which needs
    per-collection extents that the old crawler discarded.
    """

    id: str | None
    url: str
    title: str | None = None
    bbox: list[float] | None = None
    temporal: list[str | None] | None = None
    license: str | None = None
    spec_version: str | None = None
    # None when the collection declares no `table:row_count`.
    row_count: int | None = None
    asset_count: int = 0
    # Keyed by URL because an item often repeats an asset of its collection,
    # and the file counts once.
    asset_sizes: dict[str, int | None] = field(default_factory=dict)
    item_count: int = 0
    # How many of `asset_count` declared `file:size`.
    sized_asset_count: int = 0
    # The collection has items and links neither them nor a child that could,
    # so nothing reads their sizes.
    items_unlinked: bool = False
    # The collection has items that nothing in its own document counts. It
    # links none of them, and it points at a `rel="items"` endpoint, which the
    # crawler does not page, or at an item mirror that declares no row count.
    items_unenumerable: bool = False
    # The collection's own `providers`, unmodified. The spec asks every
    # Collection for them and asks nothing of a Catalog, so this is where
    # official-vs-mirror is decided (registry/provenance.py).
    providers: list[Any] | None = None


class CrawlResult(TypedDict, total=False):
    """Shape of a crawled catalog.

    A dict rather than a dataclass on purpose: every consumer reads it with
    `.get()`, and the revalidate flow hand-builds a partial result for
    catalogs it could not crawl.
    """

    id: str
    url: str
    title: str | None
    description: str | None
    stac_version: str | None
    spec_version: str | None
    spec_version_mixed: bool
    updated: str | None
    providers: list[Any] | None
    # Derived from every collection's providers, per portolan-spec core.md
    # (Source Provenance). Read them off the outermost result: a nested call
    # sees only its own subtree.
    kind: str | None
    producers: list[dict[str, str]]
    processors: list[dict[str, str]]
    host: dict[str, str] | None
    keywords: list[Any] | None
    logo: dict[str, str] | None
    # The id that the root itself declares. `id` holds the registry ID.
    catalog_id: str | None
    # The root's own `vcs` and `issues` links. registry.source sets `status`.
    vcs: dict[str, Any] | None
    issues: dict[str, Any] | None
    bbox: list[float] | None
    licenses: dict[str, int]
    collection_count: int
    # The sum over the collections that declare `table:row_count`, and how many
    # do. The sum is None when none does.
    feature_count: int | None
    feature_count_collections: int
    # None when no item was countable: no collection that has items links them
    # or declares a row count. Zero means the catalog was fully enumerable and
    # holds no items.
    item_count: int | None
    asset_count: int
    # None when nothing in the catalog declared `file:size`. Zero would read as
    # a measurement of an empty catalog; this is the absence of a measurement.
    total_size_bytes: int | None
    # True when the sum above is known to be too low. See settle_size.
    total_size_partial: bool
    # How many of `asset_count` declared no `file:size`, so the sum above
    # leaves them out.
    assets_without_size: int
    # True when a count below is a floor rather than a total: a child failed to
    # fetch, or a collection's items could not be enumerated.
    counts_partial: bool
    # "<url>: <error>" for every child the crawl could not fetch, from every
    # level of the tree. The crawl keeps going past them, so the gate reads
    # this list to refuse a submission whose tree is broken.
    fetch_failures: list[str]
    temporal_extent: list[str | None] | None
    api_type: str | None
    last_crawled: str | None
    validation: dict[str, Any]
    collections: list[CollectionSummary]
    # publish_export.py and revalidate_all.py add these after the crawl.
    first_registered: str | None
    status: str
    last_validated: str | None
    stale_since: str | None
    failure_reason: str | None


def _empty_result(catalog_url: str, catalog: Mapping[str, Any], now: datetime) -> CrawlResult:
    return {
        "url": catalog_url,
        "title": catalog.get("title"),
        "description": catalog.get("description"),
        "stac_version": catalog.get("stac_version"),
        "spec_version": declared_version(catalog),
        "spec_version_mixed": False,
        # Passed through unparsed. The spec calls this the modification signal
        # (core.md, Mirrors), and the registry has no reason to reformat it.
        "updated": catalog.get("updated"),
        "providers": catalog.get("providers"),
        # Filled in by crawl_catalog, which has the collections to derive from.
        "kind": None,
        "producers": [],
        "processors": [],
        "host": None,
        "keywords": catalog.get("keywords"),
        # Filled in by crawl_catalog, which has the fetcher needed to check the
        # image is really there.
        "logo": None,
        "catalog_id": catalog.get("id"),
        "vcs": declared_vcs(catalog),
        "issues": declared_issues(catalog),
        "bbox": None,
        "licenses": {},
        "collection_count": 0,
        "feature_count": None,
        "feature_count_collections": 0,
        "item_count": 0,
        "asset_count": 0,
        "total_size_bytes": None,
        "total_size_partial": False,
        "assets_without_size": 0,
        "counts_partial": False,
        "fetch_failures": [],
        "temporal_extent": None,
        "api_type": None,
        "last_crawled": now.isoformat(),
        # crawl_catalog fills in the two document signals, which it reports
        # for the root of a registered catalog only. `stac_valid` is not the
        # crawl's to decide: registry.validators sets it from what rashid and
        # stac-node-validator report.
        "validation": {},
        "collections": [],
    }


def _summarize_collection(url: str, collection: Mapping[str, Any]) -> CollectionSummary:
    assets = collection.get("assets") or {}
    summary = CollectionSummary(
        id=collection.get("id"),
        url=url,
        title=collection.get("title"),
        bbox=collection_bbox(collection),
        license=collection.get("license"),
        spec_version=declared_version(collection),
        row_count=_count(collection.get("table:row_count")),
        providers=collection.get("providers"),
        temporal=temporal_interval(collection),
        asset_count=len(assets),
        sized_asset_count=sum(
            isinstance(a, dict) and _count(a.get("file:size")) is not None for a in assets.values()
        ),
        asset_sizes=asset_sizes(url, collection),
    )

    # Items are counted from the links already in hand. The crawl does not
    # fetch them. The mirror does, and settle_size adds their sizes.
    has_items_endpoint = has_child = False
    for link in collection.get("links") or []:
        rel = link.get("rel")
        if rel == "item":
            summary.item_count += 1
        elif rel == "items":
            has_items_endpoint = True
        elif rel == "child":
            has_child = True
    if summary.item_count == 0:
        has_mirror, rows = _mirrored_items(collection)
        summary.item_count = rows or 0
        summary.items_unenumerable = rows is None and (has_items_endpoint or has_mirror)
        summary.items_unlinked = bool(rows) and not has_child

    return summary


def _running(total: int | None) -> int:
    """A running total, which stays an int until _settle_totals.

    Only _settle_totals turns item_count into None, after the last child. A
    None before then is a bug. It raises here, as the plain `+=` did, and does
    not restart the count at 0.
    """
    if total is None:
        raise TypeError("a running total is None before _settle_totals")
    return total


def _add_collection(
    result: CrawlResult,
    child_url: str,
    child: Mapping[str, Any],
    versions: set[str],
    bboxes: list[list[float]],
    temporal_extents: list[list[str | None]],
) -> None:
    summary = _summarize_collection(child_url, child)
    result["collections"].append(summary)
    result["collection_count"] += 1
    result["item_count"] = _running(result["item_count"]) + summary.item_count
    result["asset_count"] += summary.asset_count
    if summary.items_unenumerable:
        result["counts_partial"] = True

    if summary.bbox:
        bboxes.append(summary.bbox)
    elif (child.get("extent") or {}).get("spatial"):
        log(f"  Warning: discarding invalid bbox on {child_url}")
    if summary.temporal:
        temporal_extents.append(summary.temporal)
    elif _declared_interval(child) not in (None, [None, None]):
        log(f"  Warning: discarding invalid temporal extent on {child_url}")
    if summary.spec_version:
        versions.add(summary.spec_version)
        # A collection that declares nothing is a conformance
        # failure for the validator, not a version disagreement.
        if result["spec_version"] and summary.spec_version != result["spec_version"]:
            log(
                f"  Warning: {child_url} declares Portolan "
                f"{summary.spec_version}, catalog declares "
                f"{result['spec_version']}"
            )


def _add_subcatalog(
    result: CrawlResult,
    child_url: str,
    sub: CrawlResult,
    bboxes: list[list[float]],
    temporal_extents: list[list[str | None]],
) -> None:
    result["collections"].extend(sub["collections"])
    result["collection_count"] += sub["collection_count"]
    # A sub-catalog has already resolved an unmeasurable count to
    # None. Add what it did measure and let this level decide
    # again, over the whole merged collection list.
    result["item_count"] = _running(result["item_count"]) + (sub["item_count"] or 0)
    result["asset_count"] += sub["asset_count"]
    if sub["counts_partial"]:
        result["counts_partial"] = True
    result["fetch_failures"].extend(sub["fetch_failures"])
    if sub["bbox"]:
        bboxes.append(sub["bbox"])
    if sub["temporal_extent"]:
        temporal_extents.append(sub["temporal_extent"])
    if (
        sub["spec_version"]
        and result["spec_version"]
        and sub["spec_version"] != result["spec_version"]
    ):
        log(
            f"  Warning: {child_url} declares Portolan "
            f"{sub['spec_version']}, catalog declares "
            f"{result['spec_version']}"
        )


def settle_size(
    result: CrawlResult, mirrored: Iterable[Mapping[str, int | None]], *, complete: bool
) -> None:
    """Sum the asset sizes of the collections and `mirrored`, each URL once.

    `mirrored` holds the `asset_sizes` of each document that only the mirror
    read, such as an item. `complete` is False when the catalog links a
    document that nothing read. The crawl calls this without the mirror, and
    crawl_and_validate calls it again with the mirror.
    """
    sizes: dict[str, int | None] = {}
    for document in chain(mirrored, (c.asset_sizes for c in result["collections"])):
        for url, size in document.items():
            if size is not None or url not in sizes:
                sizes[url] = size
    known = [size for size in sizes.values() if size is not None]
    result["total_size_bytes"] = sum(known) if known else None
    result["total_size_partial"] = (
        not complete
        or result["counts_partial"]
        or len(known) < len(sizes)
        or any(c.items_unlinked for c in result["collections"])
    )


def _settle_totals(
    result: CrawlResult,
    bboxes: list[list[float]],
    temporal_extents: list[list[str | None]],
    versions: set[str],
) -> None:
    # Decided here, over `result["collections"]`, which already holds every
    # collection merged up from every sub-catalog. A nested catalog therefore
    # keeps a measurement any descendant managed to make, instead of one
    # unmeasurable branch turning the whole tree null.
    result["assets_without_size"] = sum(
        c.asset_count - c.sized_asset_count for c in result["collections"]
    )
    rows = [c.row_count for c in result["collections"] if c.row_count is not None]
    result["feature_count"] = sum(rows) if rows else None
    result["feature_count_collections"] = len(rows)
    settle_size(result, (), complete=not result["item_count"])
    if result["item_count"] == 0 and any(c.items_unenumerable for c in result["collections"]):
        result["item_count"] = None

    result["bbox"] = union_bboxes(bboxes)

    # The spec permits a mixed-version catalog and asks a validator to warn
    # rather than reject, so the registry records the disagreement instead of
    # picking a winner.
    result["spec_version_mixed"] = len(versions) > 1

    result["temporal_extent"] = _merge_intervals(temporal_extents)

    # The whole mix, weighted, rather than one license standing in for the
    # rest. A catalog of 190 ODbL-1.0 collections and 2 CC-BY-4.0 ones has a
    # mix, and any single label for it hides that. Counted from
    # `result["collections"]`, which already holds the collections merged up
    # from every sub-catalog, so a nested tree keeps its licenses instead of
    # collapsing once per level. Sorted by identifier to keep the export diff
    # quiet when nothing moved. Collections declaring no license are absent
    # here; their count is `collection_count` minus the sum of these.
    counts = Counter(c.license for c in result["collections"] if c.license)
    result["licenses"] = dict(sorted(counts.items()))


def crawl_catalog(
    catalog_url: str,
    fetcher: Fetcher,
    *,
    now: datetime | None = None,
    seen: set[str] | None = None,
    versions: set[str] | None = None,
) -> CrawlResult:
    """Crawl a catalog and everything beneath it.

    `seen` guards against a sub-catalog that links back to an ancestor. Without
    it such a catalog recurses until RecursionError, having issued thousands of
    requests first. It also means a sub-catalog reachable by two paths counts
    once rather than twice.

    `versions` collects every Portolan version declared anywhere beneath the
    root, so the outermost call can report whether the tree is of one mind. A
    nested call sees only what has been visited so far; read
    `spec_version_mixed` off the outermost result.
    """
    now = now or datetime.now(UTC)
    is_root = seen is None
    seen = seen if seen is not None else set()
    seen.add(catalog_url)
    versions = versions if versions is not None else set()

    log(f"Crawling: {catalog_url}")
    catalog = fetcher.get_json(catalog_url)
    result = _empty_result(catalog_url, catalog, now)
    if result["spec_version"]:
        versions.add(result["spec_version"])

    base = catalog_url.rsplit("/", 1)[0]
    result["api_type"] = "api" if fetcher.probe(f"{base}/search") else "static"

    # Only the registered catalog has a logo. A sub-catalog's icon belongs to
    # that sub-catalog, and the registry lists neither it nor its branding.
    #
    # The two document signals stop at the root for a different reason.
    # PORTO-CORE-061 and PORTO-CORE-062 ask every catalog and collection for
    # AGENTS.md and README.md, and both are MUST. The registry reports what the
    # registered root links and goes no deeper. Whole-tree conformance is
    # rashid's job, which registry.validators runs over a mirror of the
    # tree after the crawl. Computing these per
    # sub-catalog and dropping the answer would read as an aggregate that the
    # export never publishes.
    if is_root:
        result["logo"] = catalog_logo(catalog, catalog_url, fetcher)
        result["validation"]["has_agents_md"] = _links_to_markdown_file(
            catalog, "agents", "AGENTS.md"
        )
        result["validation"]["has_readme"] = _links_to_markdown_file(
            catalog, "describedby", "README.md"
        )

    bboxes: list[list[float]] = []
    temporal_extents: list[list[str | None]] = []

    for link in catalog.get("links", []):
        if link.get("rel") != "child":
            continue

        child_url = resolve_url(catalog_url, link["href"])
        if child_url in seen:
            log(f"  Warning: skipping already-visited child {child_url}")
            continue

        try:
            child = fetcher.get_json(child_url)

            if child.get("type") == "Collection":
                seen.add(child_url)
                _add_collection(result, child_url, child, versions, bboxes, temporal_extents)
            elif child.get("type") == "Catalog":
                sub = crawl_catalog(child_url, fetcher, now=now, seen=seen, versions=versions)
                _add_subcatalog(result, child_url, sub, bboxes, temporal_extents)

        except Exception as e:
            # The crawl keeps going: one unreachable sub-tree should not cost
            # the registry every other catalog. But the counts below are now a
            # floor, and publishing them as totals is what made a failed fetch
            # indistinguishable from a small catalog.
            result["counts_partial"] = True
            result["fetch_failures"].append(f"{child_url}: {e}")
            log(f"  Warning: Failed to fetch {child_url}: {e}")

    _settle_totals(result, bboxes, temporal_extents, versions)

    # Official or mirror, and the parties the answer rests on. Derived over
    # the merged collection list for the same reason the license mix is, so a
    # nested catalog is read whole rather than one level at a time.
    #
    # Collections only. The spec makes the collection-level declaration
    # authoritative, and rashid derives the kind from collections alone. A
    # catalog's own `providers`, at the root or below, take no part.
    provider_lists = [c.providers for c in result["collections"]]
    result["kind"] = catalog_kind(collection_kind(providers) for providers in provider_lists)
    result["producers"], result["processors"], result["host"] = parties(provider_lists)

    return result
