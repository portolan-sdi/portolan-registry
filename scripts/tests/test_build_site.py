"""The Pages site build: trees, projection, and the checks before a deploy."""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from pathlib import Path

import build_site
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import release_contract
from build_site import BuildError, Tree
from jsonschema import Draft7Validator

from registry import catalog_index, geoparquet, validators
from registry.contract import SITE_URL
from registry.export import PREFIX

REPO = Path(__file__).resolve().parents[2]
TODAY = date(2026, 10, 22)

NODE = (
    shutil.which("node")
    and (validators.SNV_RUNNER.parent / "node_modules" / "stac-node-validator").is_dir()
)


@pytest.fixture
def root(tmp_path):
    """A repository copy with the committed store and the working schemas."""
    root = tmp_path / "repo"
    shutil.copytree(REPO / "schema", root / "schema")
    # Without the catalog index, which a local index build leaves in exports/.
    shutil.copytree(REPO / "exports", root / "exports", ignore=shutil.ignore_patterns("*.parquet"))
    shutil.copytree(REPO / "site", root / "site")
    return root


def build(root, **kwargs):
    out = root.parent / "_site"
    trees = build_site.build_site(out=out, root=root, stac_validator=False, **kwargs)
    return out, trees


def read(path):
    return json.loads(path.read_text())


def first_child(doc):
    return next(link for link in doc["links"] if link["rel"] == "child")


def release(root, version="0.1.0"):
    (root / "schema" / "CHANGELOG.md").write_text(f"## [{version}] - Unreleased\n")
    release_contract.release(version, root=root, today=TODAY)


def drop_has_readme(root):
    """A breaking change: the schema and the store both lose a required field."""
    path = root / "schema" / "extension.json"
    schema = read(path)
    then = schema["definitions"]["link"]["then"]
    then["required"].remove(PREFIX + "has_readme")
    del then["properties"][PREFIX + "has_readme"]
    path.write_text(json.dumps(schema))
    store = read(root / "exports" / "catalogs.json")
    for link in store["links"]:
        link.pop(PREFIX + "has_readme", None)
    (root / "exports" / "catalogs.json").write_text(json.dumps(store))


def store_ids(root):
    return {
        link[PREFIX + "id"]
        for link in read(root / "exports" / "catalogs.json")["links"]
        if link["rel"] == "child"
    }


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.local = []

    def handle_starttag(self, _tag, attrs):
        for name, value in attrs:
            if name in ("href", "src") and value and "://" not in value:
                self.local.append(value)


def local_links(page):
    parser = _Links()
    parser.feed(page)
    return parser.local


class TestBeforeTheFirstRelease:
    def test_writes_next_only(self, root):
        out, trees = build(root)
        assert trees == [Tree("next", None)]
        assert (out / "CNAME").read_text() == "registry.portolan-sdi.org\n"
        assert (out / "next" / "schemas" / "extension.json").is_file()
        assert not (out / "schemas").exists()
        assert not (out / "v0.1").exists()

    def test_next_declares_the_working_schema(self, root):
        out, _ = build(root)
        doc = read(out / "next" / "catalogs.json")
        assert doc["stac_extensions"] == [f"{SITE_URL}/next/schemas/extension.json"]
        self_link = next(link for link in doc["links"] if link["rel"] == "self")
        assert self_link["href"] == f"{SITE_URL}/next/catalogs.json"

    def test_writes_compact_json(self, root):
        out, _ = build(root)
        assert "\n" not in (out / "next" / "catalogs.json").read_text()

    def test_splits_coverage_one_file_per_catalog(self, root):
        out, _ = build(root)
        index = read(out / "next" / "coverage" / "index.json")
        ids = {entry["id"] for entry in index["catalogs"]}
        assert ids == store_ids(root)
        for catalog_id in ids:
            record = read(out / "next" / "coverage" / f"{catalog_id}.json")
            assert record["$schema"] == f"{SITE_URL}/next/schemas/coverage.json"

    def test_parquet_has_one_row_per_catalog(self, root):
        out, _ = build(root)
        table = pq.read_table(out / "next" / "catalogs.parquet")
        assert table.num_rows == len(store_ids(root))
        assert set(table.column("portolan_registry:id").to_pylist()) == store_ids(root)

    def test_parquet_keeps_the_link_type(self, root):
        out, _ = build(root)
        types = pq.read_table(out / "next" / "catalogs.parquet").column("type").to_pylist()
        assert set(types) == {"application/json"}

    def test_replaces_an_old_build(self, root):
        out, _ = build(root)
        (out / "stale").mkdir()
        build(root)
        assert not (out / "stale").exists()


class TestAfterARelease:
    def test_writes_the_release_and_its_tree(self, root):
        release(root)
        out, trees = build(root)
        assert trees == [Tree("next", None), Tree("v0.1", (0, 1, 0))]
        assert (out / "schemas" / "v0.1.0" / "extension.json").is_file()
        doc = read(out / "v0.1" / "catalogs.json")
        assert doc["stac_extensions"] == [f"{SITE_URL}/schemas/v0.1.0/extension.json"]
        assert "v0.1/catalogs.json" in (out / "index.html").read_text()

    def test_a_release_keeps_its_shape_while_next_gains_a_field(self, root, monkeypatch):
        release(root)
        path = root / "schema" / "extension.json"
        schema = read(path)
        schema["definitions"]["link"]["then"]["properties"][PREFIX + "new_field"] = {
            "type": ["string", "null"]
        }
        path.write_text(json.dumps(schema))
        store = read(root / "exports" / "catalogs.json")
        for link in store["links"]:
            if link["rel"] == "child":
                link[PREFIX + "new_field"] = "x"
        (root / "exports" / "catalogs.json").write_text(json.dumps(store))
        # The parquet writer needs a type for the new field.
        monkeypatch.setitem(geoparquet.FIELD_TYPES, PREFIX + "new_field", pa.string())
        out, _ = build(root)
        next_child = first_child(read(out / "next" / "catalogs.json"))
        v01_child = first_child(read(out / "v0.1" / "catalogs.json"))
        assert next_child[PREFIX + "new_field"] == "x"
        assert PREFIX + "new_field" not in v01_child
        v01_columns = pq.read_schema(out / "v0.1" / "catalogs.parquet").names
        assert PREFIX + "new_field" not in v01_columns

    def test_a_breaking_store_change_fails_the_released_tree(self, root):
        """A breaking change that merges before its release must stop the deploy."""
        release(root)
        drop_has_readme(root)
        with pytest.raises(BuildError, match="v0.1/catalogs.json.*has_readme"):
            build(root)

    def test_a_breaking_release_replaces_the_previous_tree(self, root):
        release(root)
        drop_has_readme(root)
        release(root, "0.2.0")
        out, trees = build(root)
        assert trees == [Tree("next", None), Tree("v0.2", (0, 2, 0))]
        assert not (out / "v0.1").exists()
        assert (out / "schemas" / "v0.1.0" / "extension.json").is_file()
        assert (out / "schemas" / "v0.2.0" / "extension.json").is_file()
        index = (out / "index.html").read_text()
        assert "v0.2/catalogs.json" in index
        assert "v0.1/catalogs.json" not in index

    def test_a_patch_tree_passes_the_first_release_of_its_line(self, root):
        """A tool that validates with 0.1.0 keeps working after 0.1.1."""
        release(root)
        path = root / "schema" / "extension.json"
        schema = read(path)
        schema["description"] += " Edited."
        path.write_text(json.dumps(schema))
        release(root, "0.1.1")
        out, _ = build(root)
        first = root / "schemas" / "v0.1.0"
        extension = Draft7Validator(read(first / "extension.json"))
        assert list(extension.iter_errors(read(out / "v0.1" / "catalogs.json"))) == []
        coverage = Draft7Validator(read(first / "coverage.json"))
        assert list(coverage.iter_errors(read(out / "v0.1" / "coverage" / "index.json"))) == []

    def test_an_additive_release_keeps_the_line(self, root):
        release(root)
        release(root, "0.1.1")
        out, trees = build(root)
        assert trees == [Tree("next", None), Tree("v0.1", (0, 1, 1))]
        doc = read(out / "v0.1" / "catalogs.json")
        assert doc["stac_extensions"] == [f"{SITE_URL}/schemas/v0.1.1/extension.json"]


class TestChecks:
    def test_refuses_a_value_the_schema_rejects(self, root):
        store = read(root / "exports" / "catalogs.json")
        first_child(store)[PREFIX + "status"] = "bogus"
        (root / "exports" / "catalogs.json").write_text(json.dumps(store))
        with pytest.raises(BuildError, match="next/catalogs.json.*bogus"):
            build(root)

    def test_refuses_a_catalog_without_coverage(self, root):
        coverage = read(root / "exports" / "coverage-bboxes.json")
        coverage["catalogs"] = coverage["catalogs"][1:]
        (root / "exports" / "coverage-bboxes.json").write_text(json.dumps(coverage))
        with pytest.raises(BuildError, match="no coverage file for"):
            build(root)

    def test_refuses_coverage_without_a_catalog(self, root):
        coverage = read(root / "exports" / "coverage-bboxes.json")
        coverage["catalogs"].append({"id": "gone", "collection_count": 0, "collections": []})
        (root / "exports" / "coverage-bboxes.json").write_text(json.dumps(coverage))
        with pytest.raises(BuildError, match="no child link for coverage gone"):
            build(root)

    def test_refuses_a_nested_key_that_parquet_would_drop(self, root):
        store = read(root / "exports" / "catalogs.json")
        first_child(store)[PREFIX + "host"] = {"name": "H", "url": "https://h.org", "roles": []}
        (root / "exports" / "catalogs.json").write_text(json.dumps(store))
        with pytest.raises(BuildError, match="catalogs.parquet: .*portolan_registry:host.roles"):
            build(root)

    def test_refuses_a_value_with_a_bad_format(self, root):
        coverage = read(root / "exports" / "coverage-bboxes.json")
        coverage["generated"] = "yesterday"
        (root / "exports" / "coverage-bboxes.json").write_text(json.dumps(coverage))
        with pytest.raises(BuildError, match="coverage.*'yesterday' is not a 'date-time'"):
            build(root)

    def test_refuses_a_field_without_a_parquet_type(self, root, monkeypatch):
        monkeypatch.delitem(geoparquet.FIELD_TYPES, PREFIX + "host")
        with pytest.raises(BuildError, match="no parquet type .* portolan_registry:host"):
            build(root)

    def test_refuses_to_replace_a_directory_that_is_not_a_build(self, root):
        (root / "keep.txt").write_text("not a build")
        with pytest.raises(BuildError, match="not an earlier site build"):
            build_site.build_site(out=root, root=root, stac_validator=False)
        assert (root / "keep.txt").is_file()

    def test_writes_into_an_empty_directory(self, root):
        (root.parent / "_site").mkdir()
        out, _ = build(root)
        assert (out / "CNAME").is_file()

    def test_refuses_a_file_over_the_hard_limit(self, root, monkeypatch):
        monkeypatch.setattr(build_site, "MAX_FILE_BYTES", 1000)
        monkeypatch.setattr(build_site, "WARN_FILE_BYTES", 500)
        with pytest.raises(BuildError, match="files over 1000 bytes"):
            build(root)

    def test_warns_about_a_growing_file_but_still_publishes_it(self, root, monkeypatch, capsys):
        """A file between the two thresholds is a signal, not a refusal.

        One constant used to serve both roles, so an index that merely grew
        past 50 MB stopped being published at all.
        """
        monkeypatch.setattr(build_site, "WARN_FILE_BYTES", 500)
        monkeypatch.setattr(build_site, "MAX_FILE_BYTES", 50 * 1024 * 1024)
        out, _ = build(root)
        assert (out / "CNAME").is_file()
        assert "still published" in capsys.readouterr().err

    def test_cli_reports_a_refusal(self, root, monkeypatch, capsys):
        store = read(root / "exports" / "catalogs.json")
        first_child(store)[PREFIX + "status"] = "bogus"
        (root / "exports" / "catalogs.json").write_text(json.dumps(store))
        monkeypatch.chdir(root)
        assert build_site.main(["--out", "site", "--no-stac-validator"]) == 1
        assert "REFUSING TO PUBLISH" in capsys.readouterr().err

    def test_cli_builds(self, root, monkeypatch):
        monkeypatch.chdir(root)
        assert build_site.main(["--out", "_site", "--no-stac-validator"]) == 0
        assert (root / "_site" / "next" / "catalogs.json").is_file()

    def test_stac_validator_findings_stop_the_build(self, root, monkeypatch):
        finding = validators.Finding("stac-node-validator", "core", "d", "", "bad link")
        monkeypatch.setattr(
            build_site, "run_stac_node_validator", lambda path, schema_map: [finding]
        )
        with pytest.raises(BuildError, match="next/catalogs.json: core: bad link"):
            build_site.build_site(out=root.parent / "_site", root=root)

    def test_maps_the_extension_to_the_local_schema(self, root, monkeypatch):
        seen = {}

        def fake(path, schema_map):
            seen.update(schema_map)
            return []

        monkeypatch.setattr(build_site, "run_stac_node_validator", fake)
        build_site.build_site(out=root.parent / "_site", root=root)
        assert seen == {
            f"{SITE_URL}/next/schemas/extension.json": root / "schema" / "extension.json"
        }


@pytest.mark.skipif(not NODE, reason="stac-node-validator is not installed")
def test_the_built_site_passes_stac_node_validator(root):
    release(root)
    out = root.parent / "_site"
    build_site.build_site(out=out, root=root)


def write_catalog_index(root, rows=None):
    """Put a catalog index where the build reads it."""
    if rows is None:
        doc = {"type": "Catalog", "id": "example", "description": "d", "links": []}
        rows = [catalog_index.build_row("example", "https://ex.org/catalog.json", doc, [])]
    table = catalog_index.build_table(rows, generated=datetime(2026, 1, 15, tzinfo=UTC))
    path = root / catalog_index.INDEX_PATH
    catalog_index.write_index(table, path)
    return path


def data_links(doc):
    return [link for link in doc["links"] if link["rel"] == "data"]


class TestCatalogIndex:
    def test_each_tree_publishes_the_index_and_links_to_it(self, root):
        release(root)
        source = write_catalog_index(root)
        out, _ = build(root)
        for tree in ("next", "v0.1"):
            assert (out / tree / "collections.parquet").read_bytes() == source.read_bytes()
            assert data_links(read(out / tree / "catalogs.json")) == [
                {
                    "rel": "data",
                    "href": f"{SITE_URL}/{tree}/collections.parquet",
                    "type": "application/vnd.apache.parquet",
                    "title": "Catalogs and collections as GeoParquet",
                }
            ]

    def test_the_landing_page_lists_the_index(self, root):
        write_catalog_index(root)
        out, _ = build(root)
        assert "next/collections.parquet" in local_links((out / "index.html").read_text())

    def test_the_link_passes_the_extension_schema(self, root):
        write_catalog_index(root)
        out, _ = build(root)
        extension = Draft7Validator(read(root / "schema" / "extension.json"))
        assert list(extension.iter_errors(read(out / "next" / "catalogs.json"))) == []

    def test_a_site_without_an_index_has_no_link(self, root):
        out, _ = build(root)
        assert not (out / "next" / "collections.parquet").exists()
        assert data_links(read(out / "next" / "catalogs.json")) == []
        assert "collections.parquet" not in (out / "index.html").read_text()

    @pytest.mark.parametrize("content", ["other layout", "no rows"])
    def test_an_index_that_the_build_cannot_use_does_not_stop_the_deploy(
        self, root, content, capsys
    ):
        if content == "no rows":
            write_catalog_index(root, rows=[])
        else:
            pq.write_table(pa.table({"id": ["a"]}), root / catalog_index.INDEX_PATH)
        out, _ = build(root)
        assert not (out / "next" / "collections.parquet").exists()
        assert data_links(read(out / "next" / "catalogs.json")) == []
        assert "not a catalog index of this layout" in capsys.readouterr().err

    def test_an_index_over_the_hard_limit_is_left_out(self, root, monkeypatch, capsys):
        """One large file must not make check_sizes refuse the whole site."""
        path = write_catalog_index(root)
        assert build_site.usable_index(root) == path
        monkeypatch.setattr(build_site, "MAX_FILE_BYTES", 10)
        assert build_site.usable_index(root) is None
        assert "the site has no catalog index" in capsys.readouterr().err

    def test_an_index_merely_past_the_warning_size_is_still_published(
        self, root, monkeypatch, capsys
    ):
        """The regression this pair of thresholds exists to prevent.

        collections.parquet grew to 64,793,607 bytes against a single 50 MB
        constant, so the index stopped being published and the URL the
        README advertises -- the one tiles.portolan-sdi.org reads nightly --
        began answering 404. Past the warning size the index must still be
        published; only Pages' own ceiling may withhold it.
        """
        path = write_catalog_index(root)
        monkeypatch.setattr(build_site, "WARN_FILE_BYTES", 1)
        monkeypatch.setattr(build_site, "MAX_FILE_BYTES", 95 * 1024 * 1024)
        assert build_site.usable_index(root) == path
        assert "no catalog index" not in capsys.readouterr().err

    def test_the_warning_size_is_below_the_hard_limit(self):
        """A warning that cannot fire before the refusal is no warning."""
        assert build_site.WARN_FILE_BYTES < build_site.MAX_FILE_BYTES
        # Pages refuses a file over 100 MB outright, so the hard limit has
        # to stay under it for the refusal to mean anything.
        assert build_site.MAX_FILE_BYTES < 100 * 1000 * 1000


class TestIndex:
    def test_every_local_link_resolves(self, root):
        release(root)
        out, _ = build(root)
        links = local_links((out / "index.html").read_text())
        assert "style.css" in links and "_brand-vars.css" in links
        assert [link for link in links if not (out / link).is_file()] == []

    def test_shows_the_count_and_the_store_date(self, root):
        store = read(root / "exports" / "catalogs.json")
        out, _ = build(root)
        page = (out / "index.html").read_text()
        assert f"<dd>{store['count']}</dd>" in page
        assert f">{store['generated'][:10]}</time>" in page

    def test_the_datetime_attribute_has_whole_seconds(self, root):
        path = root / "exports" / "catalogs.json"
        store = read(path)
        store["generated"] = "2026-10-22T12:03:26.908696+00:00"
        path.write_text(json.dumps(store))
        out, _ = build(root)
        assert 'datetime="2026-10-22T12:03:26+00:00"' in (out / "index.html").read_text()

    @pytest.mark.parametrize("name", ["CNAME", "index.html"])
    def test_an_asset_cannot_replace_a_generated_file(self, root, name):
        (root / "site" / name).write_text("evil.example.com\n")
        with pytest.raises(BuildError, match=f"the build writes {name} itself"):
            build(root)

    def test_an_asset_directory_is_refused(self, root):
        (root / "site" / "img").mkdir()
        with pytest.raises(BuildError, match="must be files"):
            build(root)

    def test_style_uses_only_defined_brand_variables(self):
        """portolan-ops overwrites _brand-vars.css on each sync. A renamed
        variable would drop a style without an error."""
        site = REPO / "site"
        used = set(re.findall(r"var\((--[\w-]+)\)", (site / "style.css").read_text()))
        defined = set(re.findall(r"(--[\w-]+)\s*:", (site / "_brand-vars.css").read_text()))
        assert used and used <= defined

    def test_says_when_no_release_is_published(self, root):
        out, _ = build(root)
        assert "The registry has not published a release yet." in (out / "index.html").read_text()

    def test_lists_the_release_line_before_next(self, root):
        release(root)
        out, _ = build(root)
        page = (out / "index.html").read_text()
        assert "The registry has not published a release yet." not in page
        assert page.index("<code>v0.1/</code>") < page.index("<code>next/</code>")
        assert 'href="schemas/v0.1.0/extension.json"' in page
