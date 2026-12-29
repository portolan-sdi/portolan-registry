"""Building exports/catalogs.json.

The export is itself a STAC Catalog, so STAC Browser can navigate the
registry as a super-catalog of every registered catalog. Each registered
catalog becomes a rel="child" link.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from registry.entries import deprecation, load_entry
from registry.history import deprecated_since
from registry.status import parse_timestamp

EXPORT_PATH = Path("exports/catalogs.json")

ROOT_URL = (
    "https://raw.githubusercontent.com/portolan-sdi/portolan-registry"
    "/refs/heads/main/exports/catalogs.json"
)

DESCRIPTION = (
    "A unified registry of Portolan catalogs. Each child link points to a "
    "registered cloud-native STAC catalog."
)


PREFIX = "portolan_registry:"

# The registry once published these fields as bare "portolan:", which reads as
# a claim on the specification's namespace. An export written before the rename
# is still the only copy of its validation state, so accept the old spelling on
# the way in and republish it under the current one.
LEGACY_PREFIX = "portolan:"

# Fields the registry no longer publishes. A carried-forward link is read from
# the previous export and republished as it stands, so a field the crawler
# stopped writing survives in the export until this set drops it. A `removed`
# catalog makes that permanent: revalidate skips it before the crawl, so its
# link is only ever carried, and nothing else can refresh it.
RETIRED_FIELDS = frozenset(
    {
        PREFIX + "has_versions_json",
        PREFIX + "has_portolan_dir",
        PREFIX + "has_llms_txt",
    }
)

# Fields every child link must carry, and what to write when a link predates
# one. A carried link keeps the value it was published with; only a link older
# than the field takes the default. False is the same answer child_link gives
# for a catalog whose crawl recorded no validation.
CARRIED_DEFAULTS: dict[str, object] = {
    PREFIX + "has_agents_md": False,
    PREFIX + "has_readme": False,
    PREFIX + "deprecated": False,
    PREFIX + "deprecated_since": None,
    PREFIX + "deprecated_reason": None,
    PREFIX + "superseded_by": None,
    # Null and empty are what child_link writes for a catalog whose providers
    # say nothing, and a link older than these fields is in the same position:
    # the registry has not read the providers it would need.
    PREFIX + "kind": None,
    PREFIX + "producers": [],
    PREFIX + "processors": [],
    PREFIX + "host": None,
    # For older links, record the timestamp when a run next detects a failure.
    PREFIX + "stac_invalid_since": None,
    # Null is what child_link writes when no collection declares an interval.
    # A link older than the field has no interval the registry has read.
    PREFIX + "temporal_extent": None,
    # Null is what child_link writes when the root declares no such link.
    PREFIX + "vcs": None,
    PREFIX + "issues": None,
    # Null is "not measured", for a link older than these fields.
    PREFIX + "assets_without_size": None,
    PREFIX + "validation_scope": None,
}


def current_links(export: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Child links from a loaded export, every registry field current.

    Renames, drops, and backfills so a link read here has the field set this
    version of the registry publishes, whichever version wrote it.
    """
    links = []
    for link in export.get("links", []):
        if link.get("rel") != "child":
            continue
        current = {
            (PREFIX + k[len(LEGACY_PREFIX) :] if k.startswith(LEGACY_PREFIX) else k): v
            for k, v in link.items()
        }
        for retired in RETIRED_FIELDS:
            current.pop(retired, None)
        for name, default in CARRIED_DEFAULTS.items():
            # A copy, so no two links share one mutable default.
            current.setdefault(name, copy.copy(default))
        # Before `feature_count_collections`, a 0 also meant an unknown count.
        if PREFIX + "feature_count_collections" not in current:
            current[PREFIX + "feature_count"] = current.get(PREFIX + "feature_count") or None
        links.append(current)
    return links


def load_state(export_path: Path = EXPORT_PATH) -> dict[str, dict[str, Any]]:
    """Read per-catalog validation state back out of a previous export.

    The export is the only place this state is stored. Nothing else records
    whether a catalog is stale, since when, or why.
    """
    if not export_path.exists():
        return {}
    with open(export_path) as f:
        existing = json.load(f)

    state: dict[str, dict[str, Any]] = {}
    for link in current_links(existing):
        if not link.get("portolan_registry:id"):
            continue
        state[link["portolan_registry:id"]] = {
            "status": link.get("portolan_registry:status", "valid"),
            "last_validated": link.get("portolan_registry:last_validated"),
            "stale_since": link.get("portolan_registry:stale_since"),
            "failure_reason": link.get("portolan_registry:failure_reason"),
        }
    return state


def load_links(export_path: Path = EXPORT_PATH) -> dict[str, dict[str, Any]]:
    """Read the previous child links, keyed by registry id.

    Used to carry a catalog forward unchanged when this run could not crawl
    it. Dropping it instead would erase its counts and extent, taking it off
    the registry map for a transient network failure. A carried link is
    republished as it is read, so it arrives here already renamed.
    """
    if not export_path.exists():
        return {}
    with open(export_path) as f:
        existing = json.load(f)
    return {
        link["portolan_registry:id"]: link
        for link in current_links(existing)
        if link.get("portolan_registry:id")
    }


def child_link(catalog: Mapping[str, Any]) -> dict[str, Any]:
    """One rel="child" link.

    Everything the registry knows about a catalog rides inline under the
    "portolan_registry:" prefix, including the few values copied from the
    catalog itself, such as `stac_version` and `updated`. STAC defines none of
    them on a link, so an unprefixed name would read as a property of the link
    rather than of the catalog it points at. The prefix names the registry, not
    the standard: none of these fields comes from the Portolan specification,
    and a bare "portolan:" would invite a reader to look for them there.
    Spatial extent is the exception: STAC Browser reads `bbox` off a child link
    to draw the map, so it stays unprefixed.
    """
    validation = catalog.get("validation") or {}
    link = {
        "rel": "child",
        "href": catalog["url"],
        "type": "application/json",
        "title": catalog.get("title") or catalog["id"],
    }
    # Omitted rather than nulled when the extent is unknown, so a consumer
    # indexing into it fails on a missing key instead of silently on None.
    if catalog.get("bbox"):
        link["bbox"] = catalog["bbox"]
    link.update(
        {
            "portolan_registry:id": catalog["id"],
            "portolan_registry:status": catalog.get("status", "valid"),
            "portolan_registry:api_type": catalog.get("api_type"),
            "portolan_registry:spec_version": catalog.get("spec_version"),
            "portolan_registry:spec_version_mixed": catalog.get("spec_version_mixed", False),
            "portolan_registry:stac_version": catalog.get("stac_version"),
            # {href, type, title} read off the catalog's own icon link, with
            # the href resolved and the image confirmed to exist. Null when
            # the catalog publishes none, which is the common case.
            "portolan_registry:logo": catalog.get("logo"),
            # The repository and the issue tracker the root links, each with
            # what the registry found there (registry.source). Null when the
            # root declares no such link.
            "portolan_registry:vcs": catalog.get("vcs"),
            "portolan_registry:issues": catalog.get("issues"),
            "portolan_registry:updated": catalog.get("updated"),
            "portolan_registry:first_registered": catalog.get("first_registered"),
            # "official", "mirror", or null. Derived from the providers of
            # every collection beneath the catalog, never declared: the
            # specification defines the kind as a reading of the providers and
            # gives it no field of its own (portolan-spec core.md, Source
            # Provenance). Null when no collection names both a producer and a
            # host, which is the registry declining to guess.
            "portolan_registry:kind": catalog.get("kind"),
            # The evidence for the field above, trimmed to {name, url}: who
            # made the data, and who serves this copy. Published so a consumer
            # can show the parties, and re-derive the kind if it reads the
            # providers differently. Empty and null when the catalog names
            # none.
            "portolan_registry:producers": catalog.get("producers") or [],
            # Who derived this copy from the source. On a mirror this is
            # usually the party that built it, and it is the only place some
            # catalogs name that party: seven of the fourteen mirrors put a
            # storage vendor in the host field, which core.md forbids.
            "portolan_registry:processors": catalog.get("processors") or [],
            "portolan_registry:host": catalog.get("host"),
            # SPDX id -> how many collections declare it. The registry
            # publishes the mix rather than a single label, so a consumer can
            # see a catalog is mostly ODbL-1.0 with two CC-BY-4.0 collections
            # in it. Collections declaring nothing are the difference against
            # portolan_registry:collection_count.
            "portolan_registry:licenses": catalog.get("licenses") or {},
            "portolan_registry:collection_count": catalog.get("collection_count", 0),
            # Null, not zero, when the crawl could measure nothing: no
            # collection declared a row count, no item was countable, or no
            # asset declared `file:size`. A zero here would read as a catalog
            # that holds no features, items, or bytes, which is a different
            # and much stronger claim than "not measured".
            "portolan_registry:feature_count": catalog.get("feature_count"),
            "portolan_registry:feature_count_collections": catalog.get(
                "feature_count_collections", 0
            ),
            "portolan_registry:item_count": catalog.get("item_count"),
            "portolan_registry:asset_count": catalog.get("asset_count", 0),
            "portolan_registry:total_size_bytes": catalog.get("total_size_bytes"),
            # True when the sum above is known to be too low.
            "portolan_registry:total_size_partial": catalog.get("total_size_partial", False),
            "portolan_registry:assets_without_size": catalog.get("assets_without_size"),
            # True when the counts above are a floor: a child failed to fetch,
            # or a collection has items that it neither links nor counts.
            "portolan_registry:counts_partial": catalog.get("counts_partial", False),
            # [start, end] over every collection beneath the catalog: the
            # earliest start and the latest end. A null end is an open
            # interval, as in STAC. Null when no collection declares one.
            "portolan_registry:temporal_extent": catalog.get("temporal_extent"),
            "portolan_registry:last_crawled": catalog.get("last_crawled"),
            "portolan_registry:last_validated": catalog.get("last_validated"),
            "portolan_registry:stale_since": catalog.get("stale_since"),
            "portolan_registry:failure_reason": catalog.get("failure_reason"),
            # Whether rashid and stac-node-validator passed the catalog's
            # metadata tree (registry.validators). Null when the validators
            # did not run or could not finish.
            "portolan_registry:stac_valid": validation.get("stac_valid"),
            # How many documents that verdict covers, and which validator
            # releases gave it. Null when there is no verdict.
            "portolan_registry:validation_scope": validation.get("validation_scope"),
            # First detection of the current validation failure, set by
            # registry.validators.settle_stac_invalid_since.
            "portolan_registry:stac_invalid_since": validation.get("stac_invalid_since"),
            # Whether the root catalog links the two Markdown documents the
            # specification requires of it, AGENTS.md and README.md.
            "portolan_registry:has_agents_md": validation.get("has_agents_md", False),
            "portolan_registry:has_readme": validation.get("has_readme", False),
            # apply_entry_fields replaces these defaults with entry file values.
            "portolan_registry:deprecated": False,
            "portolan_registry:deprecated_since": None,
            "portolan_registry:deprecated_reason": None,
            "portolan_registry:superseded_by": None,
        }
    )
    return link


def apply_entry_fields(
    export: Mapping[str, Any],
    catalog_dir: Path,
    previous_links: Mapping[str, Mapping[str, Any]],
) -> None:
    """Copy deprecation fields from entry files to every child link.

    Read the entry files even for catalogs that were not crawled, so the
    export reflects deprecation changes for unreachable and removed catalogs.

    If Git cannot find the deprecation commit, keep the previously published
    date.
    """
    for link in export.get("links", []):
        if link.get("rel") != "child":
            continue
        catalog_id = link["portolan_registry:id"]
        path = catalog_dir / f"{catalog_id}.yaml"
        state = deprecation(load_entry(path)) if path.exists() else deprecation({})
        since = None
        if state.deprecated:
            since = deprecated_since(path) or previous_links.get(catalog_id, {}).get(
                "portolan_registry:deprecated_since"
            )
        link.update(
            {
                "portolan_registry:deprecated": state.deprecated,
                "portolan_registry:deprecated_since": since,
                "portolan_registry:deprecated_reason": state.reason,
                "portolan_registry:superseded_by": state.superseded_by,
            }
        )


def build_export(
    catalogs: Sequence[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    extra_links: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Assemble the full export document.

    `now` is explicit because publish stamps `generated` with the same
    timestamp it wrote to every `last_validated`, while revalidate takes a
    fresh one. `extra_links` carries forward already-built child links for
    catalogs this run could not crawl.
    """
    now = now or datetime.now(UTC)
    links: list[Mapping[str, Any]] = [
        {
            "rel": "root",
            "href": ROOT_URL,
            "type": "application/json",
            "title": "Portolan Registry",
        },
        {"rel": "self", "href": ROOT_URL, "type": "application/json"},
    ]
    children: list[Mapping[str, Any]] = [child_link(c) for c in catalogs]
    children.extend(extra_links)
    children.sort(key=lambda link: link["portolan_registry:id"])
    links.extend(children)

    return {
        "type": "Catalog",
        "stac_version": "1.1.0",
        "id": "portolan-registry",
        "title": "Portolan Registry",
        "description": DESCRIPTION,
        "generated": now.isoformat(),
        "count": len(children),
        "links": links,
    }


class ExportRefused(Exception):
    """Raised instead of writing an export that would lose catalogs."""


def check_export_safe(
    export: Mapping[str, Any],
    *,
    expected_ids: set[str],
    previous_state: Mapping[str, Mapping[str, Any]],
) -> None:
    """Refuse an export that drops registered catalogs or their state.

    The export is the sole store of validation state, and every writer
    regenerates it wholesale. A well-formed but truncated file silently
    destroys stale/removed history with no other copy to restore from, so
    fail the job loudly rather than commit it.
    """
    got = {
        link["portolan_registry:id"]
        for link in export.get("links", [])
        if link.get("rel") == "child" and link.get("portolan_registry:id")
    }

    missing = expected_ids - got
    if missing:
        raise ExportRefused(
            f"export is missing {len(missing)} registered catalog(s): {', '.join(sorted(missing))}"
        )

    # Only still-registered catalogs. Deleting an entry file is a deliberate
    # act, and its state should go with it; guarding those too would make
    # removing a catalog impossible.
    dropped_state = {
        cid
        for cid, st in previous_state.items()
        if cid in expected_ids and cid not in got and any(v is not None for v in st.values())
    }
    if dropped_state:
        raise ExportRefused(
            f"export would discard validation state for: {', '.join(sorted(dropped_state))}"
        )


# Fields that clear on their own when catalogs heal or leave deprecation. A
# run in which all of them are null on every link is a healthy registry.
CLEARING_FIELDS = frozenset(
    {
        PREFIX + "stale_since",
        PREFIX + "failure_reason",
        PREFIX + "stac_invalid_since",
        PREFIX + "deprecated_since",
        PREFIX + "deprecated_reason",
        PREFIX + "superseded_by",
    }
)


def _has_value(value: object) -> bool:
    # An empty list or object is what child_link writes when the registry
    # read nothing, so it counts as no value too.
    return value is not None and value != [] and value != {}


# A field must lose its value on at least this many catalogs in one run
# before the guard below refuses. One catalog that drops its own logo is a
# publisher change. Several that drop it at once point at the crawler. The
# previous export never changes after a refusal, so a refusal for a single
# catalog would stop every later run.
VANISHED_MIN_CATALOGS = 2


def check_no_vanished_fields(
    export: Mapping[str, Any],
    previous_links: Mapping[str, Mapping[str, Any]],
    *,
    crawled: Collection[str],
) -> None:
    """Refuse an export in which a field lost its value on every crawled catalog.

    A field that had a value on several catalogs and is now empty on all of
    them is a crawler regression, such as a validator that did not run.
    Consumers would read it as a fact about every catalog. Only catalogs in
    both exports count, so a removed entry file takes its values with it.
    Only catalogs that this run crawled count too. A catalog that the run
    could not crawl keeps its previous link, so its old values would hide the
    regression.
    """
    links = {
        link["portolan_registry:id"]: link
        for link in export.get("links", [])
        if link.get("rel") == "child" and link.get("portolan_registry:id")
    }
    shared = links.keys() & previous_links.keys() & set(crawled)
    if not shared:
        return
    holders: dict[str, int] = {}
    for cid in shared:
        for name, value in previous_links[cid].items():
            if name.startswith(PREFIX) and name not in CLEARING_FIELDS and _has_value(value):
                holders[name] = holders.get(name, 0) + 1
    fields = {name for name, count in holders.items() if count >= VANISHED_MIN_CATALOGS}
    vanished = sorted(
        name for name in fields if not any(_has_value(links[cid].get(name)) for cid in shared)
    )
    if vanished:
        raise ExportRefused(
            f"export has no value on any catalog for {', '.join(vanished)}, "
            "which the previous export had"
        )


# These three are rewritten on every run, whether or not a catalog moved.
# The nightly ignores them, so a quiet night writes nothing instead of
# committing fresh timestamps and pinging the site cache.
VOLATILE_FIELDS = frozenset(
    {"generated", "portolan_registry:last_crawled", "portolan_registry:last_validated"}
)

# The timestamps are still a freshness signal, so they must not freeze. A
# quiet week ends with one commit that refreshes them. This bounds their lag
# at 7 days and cuts the nightly commits from 30 a month to about 4.
TIMESTAMP_REFRESH_DAYS = 7


def _without_volatile(export: Mapping[str, Any]) -> dict[str, Any]:
    stripped = {k: v for k, v in export.items() if k not in VOLATILE_FIELDS}
    stripped["links"] = [
        {k: v for k, v in link.items() if k not in VOLATILE_FIELDS}
        for link in export.get("links", [])
    ]
    return stripped


def export_changed(
    export: Mapping[str, Any],
    export_path: Path = EXPORT_PATH,
    *,
    now: datetime | None = None,
    refresh_after: timedelta = timedelta(days=TIMESTAMP_REFRESH_DAYS),
) -> bool:
    """True when the run must write `export` to `export_path`.

    A status transition, a count, an extent, or an added or dropped catalog
    is a change. A new timestamp alone is not, until the timestamps on disk
    are older than `refresh_after`. `now` is injected so tests can age the
    file without waiting a week.
    """
    if not export_path.exists():
        return True
    try:
        with open(export_path) as f:
            previous = json.load(f)
    except (OSError, json.JSONDecodeError):
        # Overwrite an unreadable file. Do not compare against it.
        return True

    if _without_volatile(export) != _without_volatile(previous):
        return True

    now = now or datetime.now(UTC)
    written = parse_timestamp(previous.get("generated"))
    # An export with no readable `generated` has no age to check, so refresh
    # it and give the next run something to measure.
    return written is None or now - written >= refresh_after


def write_export(export: Mapping[str, Any], export_path: Path = EXPORT_PATH) -> None:
    """Write the export as pretty-printed JSON."""
    export_path.parent.mkdir(parents=True, exist_ok=True)
    with open(export_path, "w") as f:
        json.dump(export, f, indent=2)
