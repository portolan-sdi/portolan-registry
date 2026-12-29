"""Export assembly, the golden comparison, and the no-data-loss guard."""

from __future__ import annotations

import json
import math
from datetime import timedelta

import pytest
from conftest import FIXTURES, FROZEN

from registry import export as export_module
from registry.crawl import crawl_catalog
from registry.export import (
    PREFIX,
    RETIRED_FIELDS,
    TIMESTAMP_REFRESH_DAYS,
    ExportRefused,
    apply_entry_fields,
    build_export,
    check_export_safe,
    check_no_vanished_fields,
    child_link,
    current_links,
    export_changed,
    load_links,
    load_state,
)

ROOT = "https://ex.org/catalog.json"
EXPORT = FIXTURES.parent.parent.parent / "exports" / "catalogs.json"


class TestChildLink:
    def test_carries_plain_bbox(self):
        link = child_link({"id": "x", "url": ROOT, "bbox": [-1.0, -2.0, 3.0, 4.0]})
        assert link["bbox"] == [-1.0, -2.0, 3.0, 4.0]
        assert "portolan_registry:bbox" not in link

    def test_omits_bbox_when_unknown(self):
        assert "bbox" not in child_link({"id": "x", "url": ROOT})

    def test_omits_bbox_when_none(self):
        assert "bbox" not in child_link({"id": "x", "url": ROOT, "bbox": None})

    def test_publishes_null_counts_rather_than_zero(self):
        # An uncrawled catalog measured nothing. Zero would claim it holds no
        # items and no bytes, which is a stronger and different claim.
        link = child_link({"id": "x", "url": ROOT})
        assert link["portolan_registry:feature_count"] is None
        assert link["portolan_registry:feature_count_collections"] == 0
        assert link["portolan_registry:item_count"] is None
        assert link["portolan_registry:total_size_bytes"] is None
        assert link["portolan_registry:counts_partial"] is False

    def test_carries_a_measured_zero_through(self):
        # A fully enumerable catalog that really holds no items keeps its zero.
        link = child_link({"id": "x", "url": ROOT, "item_count": 0, "total_size_bytes": 0})
        assert link["portolan_registry:item_count"] == 0
        assert link["portolan_registry:total_size_bytes"] == 0

    def test_carries_the_partial_flag(self):
        link = child_link({"id": "x", "url": ROOT, "counts_partial": True})
        assert link["portolan_registry:counts_partial"] is True

    def test_carries_the_temporal_extent_with_its_open_end(self):
        extent = ["2013-01-09T00:00:00Z", None]
        link = child_link({"id": "x", "url": ROOT, "temporal_extent": extent})
        assert link["portolan_registry:temporal_extent"] == extent

    def test_publishes_a_null_temporal_extent_when_unknown(self):
        link = child_link({"id": "x", "url": ROOT})
        assert link["portolan_registry:temporal_extent"] is None

    def test_falls_back_to_id_for_title(self):
        assert child_link({"id": "x", "url": ROOT})["title"] == "x"

    def test_registry_metadata_is_prefixed(self):
        link = child_link({"id": "x", "url": ROOT, "collection_count": 7})
        assert link["portolan_registry:id"] == "x"
        assert link["portolan_registry:collection_count"] == 7

    def test_no_field_claims_the_specification_prefix(self):
        """Only the specification may name a field `portolan:`. Everything the
        registry adds on its own says so."""
        link = child_link({"id": "x", "url": ROOT})
        assert not [k for k in link if k.startswith("portolan:")]

    def test_carries_the_version_and_dates(self):
        link = child_link(
            {
                "id": "x",
                "url": ROOT,
                "spec_version": "0.1.0",
                "spec_version_mixed": True,
                "stac_version": "1.1.0",
                "updated": "2026-08-02T18:02:50Z",
                "first_registered": "2026-06-09T14:38:00+00:00",
            }
        )
        assert link["portolan_registry:spec_version"] == "0.1.0"
        assert link["portolan_registry:spec_version_mixed"] is True
        assert link["portolan_registry:stac_version"] == "1.1.0"
        assert link["portolan_registry:updated"] == "2026-08-02T18:02:50Z"
        assert link["portolan_registry:first_registered"] == "2026-06-09T14:38:00+00:00"

    def test_carries_the_logo(self):
        logo = {"href": "https://ex.org/logo.png", "type": "image/png"}
        link = child_link({"id": "x", "url": ROOT, "logo": logo})
        assert link["portolan_registry:logo"] == logo

    def test_a_catalog_without_a_logo_reports_null(self):
        """Null rather than omitted, unlike bbox: a consumer reads the whole
        object or nothing, so there is no index to fail on."""
        assert child_link({"id": "x", "url": ROOT})["portolan_registry:logo"] is None

    def test_an_undeclared_catalog_reports_nulls(self):
        link = child_link({"id": "x", "url": ROOT})
        assert link["portolan_registry:spec_version"] is None
        assert link["portolan_registry:spec_version_mixed"] is False
        assert link["portolan_registry:updated"] is None
        assert link["portolan_registry:first_registered"] is None

    @pytest.mark.parametrize("verdict", [True, False])
    def test_publishes_the_validators_verdict(self, verdict):
        link = child_link({"id": "x", "url": ROOT, "validation": {"stac_valid": verdict}})
        assert link["portolan_registry:stac_valid"] is verdict

    def test_an_unvalidated_catalog_claims_nothing(self):
        """Issue #200: the export once said true for every catalog."""
        link = child_link({"id": "x", "url": ROOT, "validation": {"has_readme": True}})
        assert link["portolan_registry:stac_valid"] is None

    def test_carries_the_provenance(self):
        link = child_link(
            {
                "id": "x",
                "url": ROOT,
                "kind": "mirror",
                "producers": [{"name": "TriMet", "url": "https://trimet.org"}],
                "host": {"name": "Chris Holmes"},
            }
        )
        assert link["portolan_registry:kind"] == "mirror"
        assert link["portolan_registry:producers"] == [
            {"name": "TriMet", "url": "https://trimet.org"}
        ]
        assert link["portolan_registry:host"] == {"name": "Chris Holmes"}

    def test_carries_the_processor_apart_from_the_producer(self):
        # catalog-1781203130384 names its converter under `processor` and a
        # storage platform under `host`.
        link = child_link(
            {
                "id": "x",
                "url": ROOT,
                "producers": [{"name": "Instituto Geográfico Nacional"}],
                "processors": [{"name": "Nissim Lebovits"}],
                "host": {"name": "Source Cooperative"},
            }
        )
        assert link["portolan_registry:processors"] == [{"name": "Nissim Lebovits"}]

    def test_a_catalog_whose_providers_say_nothing_reports_no_kind(self):
        # jrc-glofas declares no providers. Null is the registry declining to
        # guess, and an empty list is not a claim that nobody made the data.
        link = child_link({"id": "x", "url": ROOT})
        assert link["portolan_registry:kind"] is None
        assert link["portolan_registry:producers"] == []
        assert link["portolan_registry:processors"] == []
        assert link["portolan_registry:host"] is None


class TestBuildExport:
    def test_has_root_and_self_links_before_children(self):
        e = build_export([{"id": "a", "url": ROOT}], now=FROZEN)
        assert [link["rel"] for link in e["links"]] == ["root", "self", "child"]

    def test_count_matches_child_links(self):
        e = build_export([{"id": "a", "url": ROOT}, {"id": "b", "url": ROOT}], now=FROZEN)
        assert e["count"] == 2

    def test_children_are_sorted_by_id(self):
        e = build_export([{"id": "z", "url": ROOT}, {"id": "a", "url": ROOT}], now=FROZEN)
        ids = [link["portolan_registry:id"] for link in e["links"] if link["rel"] == "child"]
        assert ids == ["a", "z"]

    def test_carried_links_are_counted_and_sorted_in(self):
        e = build_export(
            [{"id": "b", "url": ROOT}],
            now=FROZEN,
            extra_links=[{"rel": "child", "portolan_registry:id": "a", "href": ROOT}],
        )
        ids = [link["portolan_registry:id"] for link in e["links"] if link["rel"] == "child"]
        assert ids == ["a", "b"]
        assert e["count"] == 2

    def test_is_a_stac_catalog(self):
        e = build_export([], now=FROZEN)
        assert e["type"] == "Catalog"
        assert e["stac_version"] == "1.1.0"
        assert e["id"] == "portolan-registry"


class TestGolden:
    def test_export_matches_the_golden(self, tree):
        """The golden pins every field the export publishes for one catalog,
        including the license mix and the declared specification version, so
        any change to the shape of a child link has to be made on purpose."""
        result = crawl_catalog(ROOT, tree, now=FROZEN)
        result.update(
            id="example",
            status="valid",
            last_validated=FROZEN.isoformat(),
            stale_since=None,
            failure_reason=None,
        )
        export = build_export([result], now=FROZEN)
        golden = json.loads((FIXTURES / "golden_export.json").read_text())
        assert export == golden


class TestLegacyPrefix:
    """An export written before the rename still holds the only copy of its
    validation state, so it has to be readable across the cutover."""

    @staticmethod
    def written(tmp_path, link):
        path = tmp_path / "catalogs.json"
        path.write_text(json.dumps({"links": [{"rel": "child", **link}]}))
        return path

    def test_reads_state_written_under_the_old_prefix(self, tmp_path):
        path = self.written(
            tmp_path,
            {
                "portolan:id": "a",
                "portolan:status": "stale",
                "portolan:stale_since": "2026-01-01T00:00:00+00:00",
                "portolan:failure_reason": "timeout",
            },
        )
        assert load_state(path)["a"] == {
            "status": "stale",
            "last_validated": None,
            "stale_since": "2026-01-01T00:00:00+00:00",
            "failure_reason": "timeout",
        }

    def test_republishes_a_carried_link_under_the_new_prefix(self, tmp_path):
        """A catalog too briefly offline to crawl is copied forward verbatim.
        Read it renamed, or the old spelling returns to the next export."""
        path = self.written(tmp_path, {"portolan:id": "a", "portolan:collection_count": 3})
        link = load_links(path)["a"]
        assert link["portolan_registry:collection_count"] == 3
        assert not [k for k in link if k.startswith("portolan:")]

    def test_leaves_unprefixed_link_fields_alone(self, tmp_path):
        path = self.written(tmp_path, {"portolan:id": "a", "href": ROOT, "bbox": [0, 0, 1, 1]})
        link = load_links(path)["a"]
        assert link["href"] == ROOT and link["bbox"] == [0, 0, 1, 1]


class TestUnknownFeatureCount:
    """A link from before `feature_count_collections` used 0 for an unknown count."""

    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            ({"feature_count": 0}, None),
            ({"feature_count": 9}, 9),
            ({"feature_count": 0, "feature_count_collections": 2}, 0),
        ],
    )
    def test_only_an_old_zero_becomes_null(self, fields, expected):
        link = {"rel": "child", **{PREFIX + k: v for k, v in fields.items()}}
        assert current_links({"links": [link]})[0][PREFIX + "feature_count"] == expected


class TestRetiredFields:
    """A carried link is republished as it is read, so reading it has to
    bring its field set up to date."""

    @staticmethod
    def written(tmp_path, link):
        path = tmp_path / "catalogs.json"
        path.write_text(json.dumps({"links": [{"rel": "child", **link}]}))
        return path

    def test_drops_a_field_the_registry_stopped_publishing(self, tmp_path):
        path = self.written(
            tmp_path,
            {
                "portolan_registry:id": "a",
                "portolan_registry:has_llms_txt": True,
                "portolan_registry:has_versions_json": False,
                "portolan_registry:has_portolan_dir": True,
            },
        )
        link = load_links(path)["a"]
        assert not [k for k in link if k in RETIRED_FIELDS]

    def test_backfills_a_field_the_link_predates(self, tmp_path):
        """A `removed` catalog is never crawled again, so carrying its link is
        the only way it reaches the export. Without a default it would arrive
        missing the fields every other child carries."""
        path = self.written(tmp_path, {"portolan_registry:id": "a"})
        link = load_links(path)["a"]
        assert link["portolan_registry:has_agents_md"] is False
        assert link["portolan_registry:has_readme"] is False
        # The schema requires the kind on every child link, and a carried
        # link has no providers the registry has read.
        assert link["portolan_registry:kind"] is None
        assert link["portolan_registry:producers"] == []
        assert link["portolan_registry:processors"] == []
        assert link["portolan_registry:host"] is None
        assert link["portolan_registry:temporal_extent"] is None

    def test_keeps_a_temporal_extent_a_carried_link_already_carries(self, tmp_path):
        extent = ["2013-01-09T00:00:00Z", None]
        path = self.written(
            tmp_path,
            {"portolan_registry:id": "a", "portolan_registry:temporal_extent": extent},
        )
        assert load_links(path)["a"]["portolan_registry:temporal_extent"] == extent

    def test_keeps_a_provenance_a_carried_link_already_carries(self, tmp_path):
        path = self.written(
            tmp_path,
            {
                "portolan_registry:id": "a",
                "portolan_registry:kind": "official",
                "portolan_registry:producers": [{"name": "TriMet"}],
            },
        )
        link = load_links(path)["a"]
        assert link["portolan_registry:kind"] == "official"
        assert link["portolan_registry:producers"] == [{"name": "TriMet"}]

    def test_backfills_the_deprecation_fields(self, tmp_path):
        link = load_links(self.written(tmp_path, {"portolan_registry:id": "a"}))["a"]
        assert link["portolan_registry:deprecated"] is False
        assert link["portolan_registry:deprecated_since"] is None
        assert link["portolan_registry:deprecated_reason"] is None
        assert link["portolan_registry:superseded_by"] is None

    def test_keeps_a_value_the_link_already_carries(self, tmp_path):
        path = self.written(
            tmp_path,
            {"portolan_registry:id": "a", "portolan_registry:has_readme": True},
        )
        assert load_links(path)["a"]["portolan_registry:has_readme"] is True


class TestExportSafety:
    def test_accepts_a_complete_export(self):
        e = build_export([{"id": "a", "url": ROOT}], now=FROZEN)
        check_export_safe(e, expected_ids={"a"}, previous_state={})

    def test_refuses_to_drop_a_registered_catalog(self):
        e = build_export([{"id": "a", "url": ROOT}], now=FROZEN)
        with pytest.raises(ExportRefused, match="missing 1 registered catalog"):
            check_export_safe(e, expected_ids={"a", "b"}, previous_state={})

    def test_refuses_to_discard_state_of_a_still_registered_catalog(self):
        e = build_export([{"id": "a", "url": ROOT}], now=FROZEN)
        with pytest.raises(ExportRefused, match="missing 1 registered catalog"):
            check_export_safe(
                e,
                expected_ids={"a", "b"},
                previous_state={"b": {"status": "stale", "stale_since": "2026-01-01"}},
            )

    def test_allows_deliberate_removal_of_an_entry(self):
        """Deleting a catalogs/*.yaml is intentional, so its state goes too.
        Guarding it would make removing a catalog impossible."""
        e = build_export([{"id": "a", "url": ROOT}], now=FROZEN)
        check_export_safe(
            e,
            expected_ids={"a"},
            previous_state={
                "a": {"status": "valid"},
                "deleted": {"status": "stale", "stale_since": "2026-01-01"},
            },
        )

    def test_ignores_previous_entries_with_no_state(self):
        e = build_export([{"id": "a", "url": ROOT}], now=FROZEN)
        check_export_safe(
            e,
            expected_ids={"a"},
            previous_state={"gone": {"status": None, "stale_since": None, "failure_reason": None}},
        )


class TestNoVanishedFields:
    """A field empty on every catalog that had a value before is a regression (#203)."""

    def links(self, *values, field="portolan_registry:logo"):
        return {f"c{i}": {"portolan_registry:id": f"c{i}", field: v} for i, v in enumerate(values)}

    def export(self, links):
        return {"links": [{"rel": "child", **link} for link in links.values()]}

    def check(self, export, previous, crawled=None):
        """Every catalog in `export` counts as crawled unless `crawled` says otherwise."""
        if crawled is None:
            crawled = {link["portolan_registry:id"] for link in export["links"]}
        check_no_vanished_fields(export, previous, crawled=crawled)

    def test_refuses_a_field_that_lost_every_value(self):
        previous = self.links({"href": "x"}, {"href": "y"}, None)
        with pytest.raises(ExportRefused, match="portolan_registry:logo"):
            self.check(self.export(self.links(None, None, None)), previous)

    def test_one_catalog_may_drop_its_own_value(self):
        """A refusal never clears, so one publisher change must not cause one."""
        previous = self.links({"href": "x"}, None)
        self.check(self.export(self.links(None, None)), previous)

    def test_accepts_a_field_that_keeps_one_value(self):
        previous = self.links({"href": "x"}, {"href": "y"})
        self.check(self.export(self.links(None, {"href": "y"})), previous)

    def test_an_empty_list_counts_as_no_value(self):
        field = "portolan_registry:producers"
        previous = self.links([{"name": "a"}], [{"name": "b"}], field=field)
        with pytest.raises(ExportRefused, match="producers"):
            self.check(self.export(self.links([], [], field=field)), previous)

    def test_a_missing_field_counts_as_no_value(self):
        field = "portolan_registry:stac_valid"
        previous = self.links(True, False, field=field)
        self.check(self.export(self.links(True, None, field=field)), previous)
        bare = {cid: {"portolan_registry:id": cid} for cid in previous}
        with pytest.raises(ExportRefused, match="stac_valid"):
            self.check(self.export(bare), previous)

    @pytest.mark.parametrize("field", sorted(export_module.CLEARING_FIELDS))
    def test_allows_fields_that_clear_on_their_own(self, field):
        previous = self.links("2026-01-01", "2026-01-02", field=field)
        self.check(self.export(self.links(None, None, field=field)), previous)

    def test_a_removed_catalog_takes_its_values_with_it(self):
        previous = self.links(None, {"href": "x"}, {"href": "y"})
        self.check(self.export(self.links(None)), previous)

    def test_a_first_export_has_nothing_to_lose(self):
        self.check(self.export(self.links(None)), {})

    def test_a_catalog_carried_forward_does_not_hide_a_loss(self):
        """A catalog the run could not crawl keeps its old link and its old values."""
        previous = self.links({"href": "x"}, {"href": "y"}, {"href": "z"})
        export = self.export(self.links(None, None, {"href": "z"}))
        with pytest.raises(ExportRefused, match="portolan_registry:logo"):
            self.check(export, previous, crawled={"c0", "c1"})

    def test_nothing_crawled_has_nothing_to_compare(self):
        previous = self.links({"href": "x"}, {"href": "y"})
        self.check(self.export(self.links(None, None)), previous, crawled=set())

    def test_the_committed_export_passes_against_itself(self):
        links = load_links(EXPORT)
        check_no_vanished_fields(json.loads(EXPORT.read_text()), links, crawled=links.keys())


class TestExportChanged:
    """What the nightly commits, and what it leaves alone."""

    LATER = FROZEN.replace(day=16)

    def written(self, tmp_path, catalogs, now=FROZEN):
        path = tmp_path / "catalogs.json"
        path.write_text(json.dumps(build_export(catalogs, now=now), indent=2))
        return path

    def catalog(self, **overrides):
        base = {
            "id": "a",
            "url": ROOT,
            "status": "valid",
            "collection_count": 3,
            "last_crawled": FROZEN.isoformat(),
            "last_validated": FROZEN.isoformat(),
        }
        return {**base, **overrides}

    def test_writes_when_there_is_no_previous_export(self, tmp_path):
        export = build_export([self.catalog()], now=FROZEN)
        assert export_changed(export, tmp_path / "catalogs.json", now=FROZEN)

    def test_ignores_a_run_that_only_moved_the_clock(self, tmp_path):
        path = self.written(tmp_path, [self.catalog()])
        tonight = self.catalog(
            last_crawled=self.LATER.isoformat(),
            last_validated=self.LATER.isoformat(),
        )
        export = build_export([tonight], now=self.LATER)
        assert not export_changed(export, path, now=self.LATER)

    def test_notices_a_status_transition(self, tmp_path):
        path = self.written(tmp_path, [self.catalog()])
        tonight = self.catalog(
            status="stale",
            stale_since=self.LATER.isoformat(),
            failure_reason="timeout",
            last_crawled=self.LATER.isoformat(),
            last_validated=self.LATER.isoformat(),
        )
        export = build_export([tonight], now=self.LATER)
        assert export_changed(export, path, now=self.LATER)

    def test_notices_a_count_change(self, tmp_path):
        path = self.written(tmp_path, [self.catalog()])
        tonight = self.catalog(collection_count=4)
        export = build_export([tonight], now=self.LATER)
        assert export_changed(export, path, now=self.LATER)

    def test_notices_a_catalog_moving_to_a_new_spec_version(self, tmp_path):
        """The whole point of tracking the version is seeing a migration."""
        path = self.written(tmp_path, [self.catalog(spec_version="0.1.0")])
        tonight = self.catalog(spec_version="0.2.0")
        export = build_export([tonight], now=self.LATER)
        assert export_changed(export, path, now=self.LATER)

    def test_notices_a_new_bbox(self, tmp_path):
        path = self.written(tmp_path, [self.catalog()])
        tonight = self.catalog(bbox=[-1.0, -2.0, 3.0, 4.0])
        export = build_export([tonight], now=self.LATER)
        assert export_changed(export, path, now=self.LATER)

    def test_notices_a_catalog_joining_the_registry(self, tmp_path):
        path = self.written(tmp_path, [self.catalog()])
        tonight = build_export([self.catalog(), self.catalog(id="b")], now=self.LATER)
        assert export_changed(tonight, path, now=self.LATER)

    def test_notices_a_catalog_leaving_the_registry(self, tmp_path):
        path = self.written(tmp_path, [self.catalog(), self.catalog(id="b")])
        export = build_export([self.catalog()], now=self.LATER)
        assert export_changed(export, path, now=self.LATER)

    def test_overwrites_an_unreadable_export(self, tmp_path):
        path = tmp_path / "catalogs.json"
        path.write_text("{ truncated")
        assert export_changed(build_export([self.catalog()]), path, now=FROZEN)

    def test_refreshes_the_timestamps_after_a_quiet_week(self, tmp_path):
        """The timestamps are a freshness signal, so they must not freeze."""
        path = self.written(tmp_path, [self.catalog()])
        week_later = FROZEN + timedelta(days=TIMESTAMP_REFRESH_DAYS)
        export = build_export([self.catalog()], now=week_later)
        assert export_changed(export, path, now=week_later)

    def test_stays_quiet_inside_the_refresh_window(self, tmp_path):
        path = self.written(tmp_path, [self.catalog()])
        day_six = FROZEN + timedelta(days=TIMESTAMP_REFRESH_DAYS - 1)
        export = build_export([self.catalog()], now=day_six)
        assert not export_changed(export, path, now=day_six)

    def test_refreshes_an_export_with_no_readable_generated(self, tmp_path):
        path = self.written(tmp_path, [self.catalog()])
        previous = json.loads(path.read_text())
        previous["generated"] = "whenever"
        path.write_text(json.dumps(previous, indent=2))
        export = build_export([self.catalog()], now=self.LATER)
        assert export_changed(export, path, now=self.LATER)


class TestCommittedExport:
    """Guards against a bad nightly reaching the repository."""

    def test_is_readable(self):
        assert EXPORT.exists(), f"{EXPORT} not found"
        assert load_state(EXPORT)

    def test_every_child_has_an_id_and_href(self):
        for link in load_links(EXPORT).values():
            assert link.get("href")
            assert link.get("portolan_registry:id")

    def test_every_bbox_is_valid_wgs84(self):
        for cid, link in load_links(EXPORT).items():
            b = link.get("bbox")
            if b is None:
                continue
            assert len(b) in (4, 6), f"{cid}: bbox has {len(b)} elements"
            assert all(not math.isnan(v) and not math.isinf(v) and abs(v) < 1e300 for v in b), (
                f"{cid}: bbox has an error value"
            )
            half = len(b) // 2
            west, south, east, north = b[0], b[1], b[half], b[half + 1]
            assert -180 <= west <= 180 and -180 <= east <= 180, f"{cid}: longitude"
            assert -90 <= south <= 90 and -90 <= north <= 90, f"{cid}: latitude"
            assert south <= north, f"{cid}: south above north"

    def test_no_portolan_prefixed_bbox(self):
        assert "portolan_registry:bbox" not in EXPORT.read_text()

    def test_every_child_carries_the_fields_the_registry_publishes(self):
        """The committed export must not lag a rename of a registry field.

        Reads the file, not load_links. load_links applies the normalizer, so
        it reports what the next run will publish rather than what the commit
        holds. This test asks the second question.

        Asymmetric on purpose. A field the export carries and child_link no
        longer writes is drift, and the nightly cannot always clear it. A
        field child_link writes and the export lacks is a pending publish,
        which the next run fixes on its own.
        """
        current = {k for k in child_link({"id": "x", "url": ROOT}) if k.startswith("portolan_")}
        with open(EXPORT) as f:
            raw = json.load(f)
        for link in raw["links"]:
            if link.get("rel") != "child":
                continue
            cid = link.get("portolan_registry:id")
            unknown = {k for k in link if k.startswith("portolan")} - current
            assert not unknown, f"{cid}: export carries retired field(s) {unknown}"

    def test_carries_no_bare_portolan_prefix(self):
        """`portolan:` belongs to the specification. Registry-only fields
        answer to `portolan_registry:` so a reader can tell which is which."""
        assert '"portolan:' not in EXPORT.read_text()


DEPRECATION_FIELDS = (
    "portolan_registry:deprecated",
    "portolan_registry:deprecated_since",
    "portolan_registry:deprecated_reason",
    "portolan_registry:superseded_by",
)


class TestApplyEntryFields:
    """Deprecation fields come from entry files, including after failed crawls (#234)."""

    @pytest.fixture(autouse=True)
    def no_git(self, monkeypatch):
        """Set the date Git returns, or `None` if no date is available."""
        self.since = None
        monkeypatch.setattr(export_module, "deprecated_since", lambda path: self.since)

    def entries(self, tmp_path, **files):
        catalogs = tmp_path / "catalogs"
        catalogs.mkdir(exist_ok=True)
        for stem, body in files.items():
            (catalogs / f"{stem}.yaml").write_text(f"url: {ROOT}\n{body}")
        return catalogs

    def export_of(self, *links):
        return build_export(
            [], extra_links=[{"rel": "child", "href": ROOT, **link} for link in links]
        )

    def child(self, export, catalog_id):
        return next(
            link for link in export["links"] if link.get("portolan_registry:id") == catalog_id
        )

    def test_child_link_writes_the_defaults(self):
        link = child_link({"id": "x", "url": ROOT})
        assert link["portolan_registry:deprecated"] is False
        assert all(link[k] is None for k in DEPRECATION_FIELDS[1:])

    def test_writes_the_entry_fields_onto_a_carried_link(self, tmp_path):
        """Publish deprecation changes even when the crawl fails."""
        self.since = "2026-10-16T09:12:00+00:00"
        catalogs = self.entries(
            tmp_path,
            old="deprecated: true\nsuperseded_by: new\ndeprecated_reason: Replaced.\n",
        )
        export = self.export_of(
            {"portolan_registry:id": "old", "portolan_registry:status": "valid"}
        )
        apply_entry_fields(export, catalogs, {})
        link = self.child(export, "old")
        assert link["portolan_registry:deprecated"] is True
        assert link["portolan_registry:deprecated_since"] == "2026-10-16T09:12:00+00:00"
        assert link["portolan_registry:deprecated_reason"] == "Replaced."
        assert link["portolan_registry:superseded_by"] == "new"

    def test_the_flag_alone_publishes_nulls_for_the_rest(self, tmp_path):
        catalogs = self.entries(tmp_path, old="deprecated: true\n")
        export = self.export_of({"portolan_registry:id": "old"})
        apply_entry_fields(export, catalogs, {})
        link = self.child(export, "old")
        assert link["portolan_registry:deprecated"] is True
        assert link["portolan_registry:deprecated_reason"] is None
        assert link["portolan_registry:superseded_by"] is None

    def test_an_un_deprecation_clears_a_carried_flag(self, tmp_path):
        catalogs = self.entries(tmp_path, old="")
        export = self.export_of(
            {
                "portolan_registry:id": "old",
                "portolan_registry:deprecated": True,
                "portolan_registry:deprecated_since": "2026-10-16T09:12:00+00:00",
                "portolan_registry:deprecated_reason": "Replaced.",
                "portolan_registry:superseded_by": "new",
            }
        )
        apply_entry_fields(export, catalogs, {})
        link = self.child(export, "old")
        assert link["portolan_registry:deprecated"] is False
        assert all(link[k] is None for k in DEPRECATION_FIELDS[1:])

    def test_a_shallow_clone_keeps_the_published_date(self, tmp_path):
        catalogs = self.entries(tmp_path, old="deprecated: true\n")
        export = self.export_of({"portolan_registry:id": "old"})
        previous = {"old": {"portolan_registry:deprecated_since": "2026-10-16T09:12:00+00:00"}}
        apply_entry_fields(export, catalogs, previous)
        assert (
            self.child(export, "old")["portolan_registry:deprecated_since"]
            == "2026-10-16T09:12:00+00:00"
        )

    def test_root_and_self_links_are_left_alone(self, tmp_path):
        catalogs = self.entries(tmp_path, old="deprecated: true\n")
        export = self.export_of({"portolan_registry:id": "old"})
        apply_entry_fields(export, catalogs, {})
        for link in export["links"][:2]:
            assert not any(k in link for k in DEPRECATION_FIELDS)
