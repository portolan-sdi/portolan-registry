"""The validator wrappers and the verdict they reduce to.

Most tests replace the subprocess with a stub, so what is under test is how
the registry reads each tool's report. The tests in TestRealTools run the
pinned rashid and stac-node-validator, and skip when they are not installed
(`uv run --group validators`, `npm ci --prefix scripts/stac-node-validator`).
"""

from __future__ import annotations

import functools
import json
import shutil
import subprocess
import threading
from importlib import metadata

import pytest
from conftest import FROZEN, FakeFetcher

from registry import validators
from registry.fetch import NotFound
from registry.mirror import Mirror
from registry.validators import (
    SNV_RUNNER,
    Finding,
    RuleGroup,
    ValidatorError,
    crawl_and_validate,
    group_findings,
    run_rashid,
    run_stac_node_validator,
    settle_stac_invalid_since,
    settle_stac_valid,
    validator_versions,
)

ROOT = "https://ex.org/catalog.json"


def stub(returncode=0, stdout="", stderr=""):
    calls = []

    def run(command, **kw):
        calls.append(command)
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)

    run.calls = calls
    return run


def rashid_report(*findings):
    rules = {f["rule_id"] for f in findings}
    return json.dumps(
        {
            "passed": not any(f["severity"] == "error" for f in findings),
            "summary": {
                "by_rule": [{"rule_id": r, "description": f"{r} text"} for r in sorted(rules)]
            },
            "findings": list(findings),
        }
    )


def finding(rule_id="PTL-X-001", path="catalog.json", message="bad", tool="rashid"):
    return Finding(tool, rule_id, f"{rule_id} text", path, message)


class TestGroupFindings:
    def test_one_group_per_rule_with_a_count(self):
        groups = group_findings([finding(), finding(), finding("PTL-Y-002")])
        assert [(g.rule_id, g.count) for g in groups] == [("PTL-X-001", 2), ("PTL-Y-002", 1)]

    def test_keeps_three_examples(self):
        groups = group_findings([finding(path=f"c{i}.json") for i in range(10)])
        assert groups[0].examples == ["c0.json: bad", "c1.json: bad", "c2.json: bad"]
        assert groups[0].count == 10

    def test_the_same_rule_id_from_two_tools_stays_apart(self):
        groups = group_findings([finding(tool="rashid"), finding(tool="fetch")])
        assert len(groups) == 2

    def test_most_frequent_rule_first(self):
        groups = group_findings([finding("A")] + [finding("B")] * 3)
        assert [g.rule_id for g in groups] == ["B", "A"]


class TestRender:
    def test_names_the_tool_rule_and_count(self):
        text = RuleGroup("rashid", "PTL-FIL-001", "need AGENTS.md", 5, ["a: x"]).render()
        assert text.splitlines()[0] == "rashid PTL-FIL-001 (5 findings): need AGENTS.md"
        assert text.splitlines()[-1] == "  - and 4 more"

    def test_quotes_each_example_as_code(self):
        text = RuleGroup("rashid", "R", "d", 1, ["a.json: title `@someone`"]).render()
        assert text.splitlines()[1] == "  - `a.json: title '@someone'`"

    def test_a_blank_line_cannot_end_the_code_span(self):
        """A blank line closes a code span, and the mention after it renders."""
        example = "a.json: /assets/a\n\n@octocat ![x](https://e.org/x.png)"
        text = RuleGroup("stac-node-validator", "core", "d", 1, [example]).render()
        assert len(text.splitlines()) == 2
        assert text.splitlines()[1] == (
            "  - `a.json: /assets/a @octocat ![x](https://e.org/x.png)`"
        )

    def test_a_schema_url_rule_id_is_quoted(self):
        rule = "https://e.org/v1.0.0/schema.json\n\n@octocat"
        header = RuleGroup("stac-node-validator", rule, "d", 1, []).render().splitlines()[0]
        assert (
            header
            == "stac-node-validator `https://e.org/v1.0.0/schema.json @octocat` (1 finding): d"
        )


class TestRashid:
    def test_passes_the_flags_the_gate_needs(self, tmp_path):
        run = stub(stdout=rashid_report())
        run_rashid(tmp_path, run=run)
        command = run.calls[0]
        assert command[:2] == ["rashid", "check"]
        for flag in ("--json", "--no-data", "--schema", "--schema-allow-network"):
            assert flag in command
        assert "--data" not in command and "--live" not in command
        assert command[-1] == str(tmp_path)

    def test_keeps_errors_and_drops_warnings(self, tmp_path):
        report = rashid_report(
            {"rule_id": "PTL-A", "severity": "error", "path": "c.json", "message": "m"},
            {"rule_id": "PTL-B", "severity": "warning", "path": "c.json", "message": "w"},
        )
        found = run_rashid(tmp_path, run=stub(returncode=1, stdout=report))
        assert found == [Finding("rashid", "PTL-A", "PTL-A text", "c.json", "m")]

    def test_a_usage_error_is_not_a_verdict(self, tmp_path):
        with pytest.raises(ValidatorError, match="exited 2"):
            run_rashid(tmp_path, run=stub(returncode=2, stderr="No such option"))

    def test_output_that_is_not_json_is_not_a_verdict(self, tmp_path):
        with pytest.raises(ValidatorError, match="no JSON"):
            run_rashid(tmp_path, run=stub(returncode=1, stdout="Traceback"))

    def test_a_missing_binary_is_not_a_pass(self, tmp_path):
        def run(command, **kw):
            raise FileNotFoundError(command[0])

        with pytest.raises(ValidatorError, match="not installed"):
            run_rashid(tmp_path, run=run)


class TestStacNodeValidator:
    def test_reads_findings_by_schema(self, tmp_path):
        out = json.dumps(
            {
                "files_checked": 1,
                "findings": [{"path": "c.json", "schema": "core", "message": "/id must be string"}],
            }
        )
        found = run_stac_node_validator(tmp_path, run=stub(stdout=out))
        assert [(f.tool, f.rule_id, f.path) for f in found] == [
            ("stac-node-validator", "core", "c.json")
        ]

    def test_runs_the_committed_runner(self, tmp_path):
        run = stub(stdout='{"files_checked": 0, "findings": []}')
        run_stac_node_validator(tmp_path, run=run)
        assert run.calls[0][0] == "node"
        assert run.calls[0][1].endswith("stac-node-validator/report.cjs")

    def test_passes_each_schema_map_as_one_argument(self, tmp_path):
        run = stub(stdout='{"files_checked": 0, "findings": []}')
        local = tmp_path / "extension.json"
        run_stac_node_validator(tmp_path, run=run, schema_map={"https://ext/s.json": local})
        assert run.calls[0][2:] == [str(tmp_path), f"https://ext/s.json={local}"]

    def test_a_crash_is_not_a_verdict(self, tmp_path):
        with pytest.raises(ValidatorError, match="exited 1"):
            run_stac_node_validator(tmp_path, run=stub(returncode=1, stderr="boom"))

    def test_each_kind_of_schema_has_its_own_description(self, tmp_path):
        extension = "https://stac-extensions.github.io/file/v2.1.0/schema.json"
        out = json.dumps(
            {
                "files_checked": 1,
                "findings": [
                    {"path": "c.json", "schema": schema, "message": "m"}
                    for schema in ("core", "skipped", extension)
                ],
            }
        )
        found = run_stac_node_validator(tmp_path, run=stub(stdout=out))
        assert [f.description for f in found] == [
            "the STAC core schema rejects the object",
            "the object declares no STAC version that can be validated",
            "the extension schema rejects the object",
        ]


class TestValidateMirror:
    def test_runs_both_validators_on_the_mirror(self, tmp_path, monkeypatch):
        seen = []

        def fake(name):
            def run(mirror_dir):
                seen.append((name, mirror_dir))
                return [finding(name)]

            return run

        monkeypatch.setattr(validators, "run_rashid", fake("R"))
        monkeypatch.setattr(validators, "run_stac_node_validator", fake("S"))
        found = validators.validate_mirror(tmp_path)
        assert [f.rule_id for f in found] == ["R", "S"]
        assert sorted(seen) == [("R", tmp_path), ("S", tmp_path)]

    def test_runs_the_validators_at_the_same_time(self, tmp_path, monkeypatch):
        # Each fake waits for the other to start. In sequence, the first
        # one waits alone and the barrier breaks.
        barrier = threading.Barrier(2, timeout=5)

        def fake(name):
            def run(mirror_dir):
                barrier.wait()
                return [finding(name)]

            return run

        monkeypatch.setattr(validators, "run_rashid", fake("R"))
        monkeypatch.setattr(validators, "run_stac_node_validator", fake("S"))
        assert [f.rule_id for f in validators.validate_mirror(tmp_path)] == ["R", "S"]

    def test_a_validator_that_cannot_run_raises(self, tmp_path, monkeypatch):
        def broken(mirror_dir):
            raise ValidatorError("stac-node-validator exited 2")

        monkeypatch.setattr(validators, "run_rashid", lambda d: [finding("R")])
        monkeypatch.setattr(validators, "run_stac_node_validator", broken)
        with pytest.raises(ValidatorError, match="exited 2"):
            validators.validate_mirror(tmp_path)


def catalog_tree():
    return FakeFetcher(
        docs={
            ROOT: {
                "type": "Catalog",
                "links": [{"rel": "child", "href": "./a/collection.json"}],
            },
            "https://ex.org/a/collection.json": {"type": "Collection", "links": []},
        }
    )


class TestCrawlAndValidate:
    def test_a_clean_report_is_valid(self):
        f = catalog_tree()
        result, report = crawl_and_validate(ROOT, lambda: f, now=FROZEN, validate=lambda d: [])
        assert report.passed is True
        assert result["validation"]["stac_valid"] is True

    def test_any_finding_is_invalid(self):
        f = catalog_tree()
        result, report = crawl_and_validate(
            ROOT, lambda: f, now=FROZEN, validate=lambda d: [finding()]
        )
        assert report.passed is False
        assert result["validation"]["stac_valid"] is False
        assert report.groups[0].rule_id == "PTL-X-001"

    def test_the_validators_read_the_mirror(self):
        seen = {}

        def validate(mirror_dir):
            seen["files"] = sorted(
                p.relative_to(mirror_dir).as_posix() for p in mirror_dir.rglob("*.json")
            )
            return []

        f = catalog_tree()
        crawl_and_validate(ROOT, lambda: f, now=FROZEN, validate=validate)
        assert seen["files"] == ["a/collection.json", "catalog.json"]

    def test_a_child_that_did_not_fetch_leaves_no_answer(self):
        """A slow host says nothing about the catalog. The gate still fails
        a new entry on the FETCH group, see test_validate_entries."""
        f = catalog_tree()
        f.docs["https://ex.org/a/collection.json"] = TimeoutError("timed out")
        result, report = crawl_and_validate(ROOT, lambda: f, now=FROZEN, validate=lambda d: [])
        assert report.passed is None
        assert result["validation"]["stac_valid"] is None
        assert [(g.tool, g.rule_id) for g in report.groups] == [("fetch", "FETCH")]
        assert "https://ex.org/a/collection.json" in report.groups[0].examples[0]

    def test_a_finding_beside_a_fetch_failure_is_invalid(self):
        f = catalog_tree()
        f.docs["https://ex.org/a/collection.json"] = TimeoutError("timed out")
        _, report = crawl_and_validate(ROOT, lambda: f, now=FROZEN, validate=lambda d: [finding()])
        assert report.passed is False

    def test_a_mirror_that_cannot_be_written_leaves_no_answer(self):
        """An item at ./a and another at ./a/item.json need `a` as a file and
        as a directory. The old code raised, and the nightly marked the
        catalog stale."""
        called = []
        f = FakeFetcher(
            docs={
                ROOT: {
                    "type": "Catalog",
                    "links": [
                        {"rel": "item", "href": "./a"},
                        {"rel": "item", "href": "./a/item.json"},
                    ],
                },
                "https://ex.org/a": {"type": "Feature", "id": "a"},
                "https://ex.org/a/item.json": {"type": "Feature", "id": "b"},
            }
        )
        result, report = crawl_and_validate(
            ROOT, lambda: f, now=FROZEN, validate=lambda d: called.append(d) or []
        )
        assert called == []
        assert report.passed is None
        assert "the mirror is incomplete" in report.error
        assert result["validation"]["stac_valid"] is None

    def test_a_mirror_at_its_limit_leaves_no_answer(self, monkeypatch):
        monkeypatch.setattr(validators, "Mirror", functools.partial(Mirror, max_documents=2))
        f = catalog_tree()
        f.docs["https://ex.org/a/collection.json"]["links"] = [
            {"rel": "item", "href": f"./i{n}.json"} for n in range(5)
        ]
        _, report = crawl_and_validate(ROOT, lambda: f, now=FROZEN, validate=lambda d: [])
        assert report.passed is None
        assert "more than 2 documents" in report.error

    def test_a_validator_that_cannot_run_leaves_no_answer(self):
        def validate(mirror_dir):
            raise ValidatorError("rashid is not installed")

        f = catalog_tree()
        result, report = crawl_and_validate(ROOT, lambda: f, now=FROZEN, validate=validate)
        assert report.passed is None
        assert report.error == "rashid is not installed"
        assert result["validation"]["stac_valid"] is None

    def test_an_unfetchable_root_still_raises(self):
        with pytest.raises(NotFound):
            crawl_and_validate(ROOT, FakeFetcher, now=FROZEN, validate=lambda d: [])

    def test_the_default_validator_is_looked_up_at_call_time(self, monkeypatch):
        monkeypatch.setattr(validators, "validate_mirror", lambda d: [finding("PATCHED")])
        f = catalog_tree()
        _, report = crawl_and_validate(ROOT, lambda: f, now=FROZEN)
        assert report.groups[0].rule_id == "PATCHED"


class TestValidationScope:
    ITEMS = [{"rel": "item", "href": f"./i{n}.json"} for n in range(3)]

    def scope(self, f, findings=()):
        result, _ = crawl_and_validate(ROOT, lambda: f, now=FROZEN, validate=lambda d: findings)
        return result["validation"]["validation_scope"]

    def tree(self):
        """Six linked documents: the root, a collection, three items, and a
        child outside the root's directory. One item does not exist."""
        f = catalog_tree()
        f.docs[ROOT]["links"].append({"rel": "child", "href": "https://other.org/catalog.json"})
        f.docs["https://other.org/catalog.json"] = {"type": "Catalog", "links": []}
        f.docs["https://ex.org/a/collection.json"]["links"] = self.ITEMS
        for n in range(2):
            f.docs[f"https://ex.org/a/i{n}.json"] = {"type": "Feature", "id": str(n)}
        f.docs["https://ex.org/README.md"] = "# A sidecar is not a linked document"
        return f

    @pytest.mark.parametrize("findings", [[], [finding()]])
    def test_counts_linked_and_checked_documents(self, findings):
        scope = self.scope(self.tree(), findings)
        assert (scope["documents_linked"], scope["documents_checked"]) == (6, 4)

    def test_a_document_the_validators_skip_is_not_checked(self):
        """rashid reads only `.json` files."""
        f = catalog_tree()
        f.docs["https://ex.org/a/collection.json"]["links"] = [{"rel": "item", "href": "./i/1"}]
        f.docs["https://ex.org/a/i/1"] = {"type": "Feature", "id": "1"}
        scope = self.scope(f)
        assert (scope["documents_linked"], scope["documents_checked"]) == (3, 2)

    def test_an_unknown_version_leaves_no_answer(self, monkeypatch):
        """An exception here would mark a reachable catalog stale."""
        run = stub(stdout="rashid")
        monkeypatch.setattr(
            validators, "validator_versions", functools.partial(validator_versions, run=run)
        )
        result, report = crawl_and_validate(
            ROOT, catalog_tree, now=FROZEN, validate=lambda d: [finding()]
        )
        assert report.error == "rashid reported no version"
        assert result["validation"]["stac_valid"] is None
        assert result["validation"]["validation_scope"] is None

    def test_items_of_an_outside_collection_are_linked_and_not_fetched(self):
        f = catalog_tree()
        outside = "https://other.org/b/collection.json"
        f.docs[ROOT]["links"].append({"rel": "child", "href": outside})
        f.docs[outside] = {"type": "Collection", "links": self.ITEMS}
        scope = self.scope(f)
        assert (scope["documents_linked"], scope["documents_checked"]) == (6, 2)
        assert not [c for c in f.calls if "other.org/b/i" in c]

    def test_a_missing_document_with_a_long_name_keeps_the_answer(self):
        """No file system holds a 300-character name, and a probe for one raises."""
        f = catalog_tree()
        f.docs["https://ex.org/a/collection.json"]["links"] = [
            {"rel": "item", "href": f"./{'x' * 300}.json"}
        ]
        scope = self.scope(f)
        assert (scope["documents_linked"], scope["documents_checked"]) == (3, 2)

    def test_no_verdict_has_no_scope(self):
        f = self.tree()
        f.docs["https://ex.org/a/i2.json"] = TimeoutError("timed out")
        assert self.scope(f) is None


class TestItemSizes:
    ITEM = "https://ex.org/a/1.json"
    TILE = {"type": "Feature", "assets": {"data": {"href": "./1.tif", "file:size": 100}}}
    OVERVIEW = {"o": {"href": "./o.tif", "file:size": 7}}
    LINK = {"rel": "item", "href": "./1.json"}

    def crawl(self, *links, assets=None, docs=None):
        f = catalog_tree()
        f.docs["https://ex.org/a/collection.json"] = {
            "type": "Collection",
            "assets": assets or {},
            "links": list(links),
        }
        f.docs |= docs or {self.ITEM: self.TILE}
        result, _ = crawl_and_validate(ROOT, lambda: f, now=FROZEN, validate=lambda d: [])
        assert result["counts_partial"] is False
        return result["total_size_bytes"], result["total_size_partial"]

    def test_the_total_includes_item_assets(self):
        assert self.crawl(self.LINK, assets=self.OVERVIEW) == (107, False)

    @pytest.mark.parametrize("size", [{"file:size": 100}, {}])
    def test_an_asset_of_the_collection_and_the_item_counts_once(self, size):
        """One declared size is enough when both list the file."""
        shared = {"t": {"href": "./1.tif", **size}}
        assert self.crawl(self.LINK, assets=shared) == (100, False)

    def test_an_item_asset_without_a_size_makes_the_total_partial(self):
        item = {"type": "Feature", "assets": {"data": {"href": "./1.tif"}}}
        assert self.crawl(self.LINK, docs={self.ITEM: item}) == (None, True)

    @pytest.mark.parametrize("item", [TimeoutError("slow"), NotFound("404"), "not JSON"])
    def test_an_item_that_was_not_read_makes_the_total_partial(self, item):
        got = self.crawl(self.LINK, assets=self.OVERVIEW, docs={self.ITEM: item})
        assert got == (7, True)

    def test_an_item_outside_the_tree_makes_the_total_partial(self):
        outside = {"rel": "item", "href": "https://other.org/2.json"}
        assert self.crawl(self.LINK, outside) == (100, True)

    @pytest.mark.parametrize(("item", "partial"), [(TILE, False), (NotFound("404"), True)])
    def test_reads_items_that_a_catalog_below_the_collection_groups(self, item, partial):
        year = {"type": "Catalog", "links": [{"rel": "item", "href": "../1.json"}]}
        docs = {"https://ex.org/a/2024/catalog.json": year, self.ITEM: item}
        child = {"rel": "child", "href": "./2024/catalog.json"}
        got = self.crawl(child, assets=self.OVERVIEW, docs=docs)
        assert got == (7 if partial else 107, partial)

    def test_includes_a_collection_below_the_collection(self):
        """Only the mirror reads it, because the crawl stops at a collection."""
        nested = {"type": "Collection", "assets": self.OVERVIEW}
        child = {"rel": "child", "href": "./b/collection.json"}
        docs = {"https://ex.org/a/b/collection.json": nested}
        assert self.crawl(child, docs=docs) == (7, False)

    def test_an_item_mirror_without_item_links_makes_the_total_partial(self):
        mirror = {
            "href": "./items.parquet",
            "roles": ["collection-mirror"],
            "table:row_count": 9,
            "file:size": 5,
        }
        assert self.crawl(assets={"items": mirror}) == (5, True)


def answered(value):
    return {"validation": {"stac_valid": value, "validation_scope": None}}


class TestSettleStacValid:
    SCOPE = {"documents_linked": 2, "documents_checked": 2, "validators": []}
    LINK = {
        "href": ROOT,
        "portolan_registry:stac_valid": True,
        "portolan_registry:validation_scope": SCOPE,
    }

    def test_no_answer_keeps_the_published_one(self):
        result = answered(None)
        settle_stac_valid(result, ROOT, self.LINK)
        assert result["validation"]["stac_valid"] is True
        assert result["validation"]["validation_scope"] == self.SCOPE

    def test_an_answer_replaces_the_published_one(self):
        result = answered(False)
        settle_stac_valid(result, ROOT, self.LINK)
        assert result["validation"]["stac_valid"] is False
        assert result["validation"]["validation_scope"] is None

    def test_a_new_url_does_not_inherit_the_old_answer(self):
        result = answered(None)
        settle_stac_valid(result, "https://other.org/catalog.json", self.LINK)
        assert result["validation"]["stac_valid"] is None

    def test_no_published_answer_stays_none(self):
        result = answered(None)
        settle_stac_valid(result, ROOT, {"href": ROOT, "portolan_registry:stac_valid": None})
        assert result["validation"]["stac_valid"] is None
        settle_stac_valid(result, ROOT, None)
        assert result["validation"]["stac_valid"] is None


class TestSettleStacInvalidSince:
    """Record the first detection of the current validation failure (#252)."""

    SINCE = "2026-01-01T00:00:00+00:00"
    FAILING = {"href": ROOT, "portolan_registry:stac_invalid_since": SINCE}
    PASSING = {"href": ROOT, "portolan_registry:stac_invalid_since": None}

    def settle(self, passed, link, *, url=ROOT, now=FROZEN):
        result = answered(passed)
        started = settle_stac_invalid_since(result, passed, url, link, now=now)
        return result["validation"]["stac_invalid_since"], started

    def test_a_new_failure_starts_now(self):
        assert self.settle(False, self.PASSING) == (FROZEN.isoformat(), True)

    def test_a_failure_with_no_published_date_starts_now(self):
        """Record a timestamp when an older link first fails validation with this field present."""
        assert self.settle(False, {"href": ROOT}) == (FROZEN.isoformat(), True)
        assert self.settle(False, None) == (FROZEN.isoformat(), True)

    def test_a_continued_failure_keeps_its_date(self):
        assert self.settle(False, self.FAILING) == (self.SINCE, False)

    def test_a_pass_clears_the_date(self):
        assert self.settle(True, self.FAILING) == (None, False)

    def test_no_answer_keeps_the_published_date(self):
        assert self.settle(None, self.FAILING) == (self.SINCE, False)
        assert self.settle(None, self.PASSING) == (None, False)

    def test_a_new_url_does_not_inherit_the_old_date(self):
        other = "https://other.org/catalog.json"
        assert self.settle(False, self.FAILING, url=other) == (FROZEN.isoformat(), True)
        assert self.settle(None, self.FAILING, url=other) == (None, False)


TOOLS = (
    shutil.which("rashid")
    and shutil.which("node")
    and (validators.SNV_RUNNER.parent / "node_modules" / "stac-node-validator").is_dir()
)


class EmptyFetcher(FakeFetcher):
    """Answers `{}` for every URL: a root that is JSON and nothing more."""

    def get_json(self, url, timeout=30):
        self.calls.append(url)
        return {}

    def get_bytes(self, url, timeout=30):
        self.calls.append(f"BYTES {url}")
        return b"{}"


@pytest.mark.skipif(not TOOLS, reason="rashid and stac-node-validator are not installed")
class TestRealTools:
    def test_an_empty_root_fails(self):
        """Issue #200: a root that returns `{}` passed the old gate."""
        _, report = crawl_and_validate(ROOT, EmptyFetcher, now=FROZEN)
        assert report.error is None
        assert report.passed is False
        assert "rashid" in {g.tool for g in report.groups}
        assert "stac-node-validator" in {g.tool for g in report.groups}

    def test_the_versions_are_the_ones_that_run(self):
        installed = SNV_RUNNER.parent / "node_modules/stac-node-validator/package.json"
        assert validator_versions() == [
            {"name": "rashid", "version": metadata.version("rashid")},
            {
                "name": "stac-node-validator",
                "version": json.loads(installed.read_text())["version"],
            },
        ]

    def test_percent_encoded_links_resolve_in_the_mirror(self):
        """The mirror kept `%C3%B2` in a file name, and rashid looks for `ò`."""

        def link(rel, href):
            return {"rel": rel, "href": href, "type": "application/json"}

        land = "https://ex.org/S%C3%B2l"
        f = FakeFetcher(
            docs={
                ROOT: {
                    "type": "Catalog",
                    "stac_version": "1.1.0",
                    "id": "root",
                    "description": "A catalog with one collection.",
                    "links": [
                        link("root", "./catalog.json"),
                        link("child", "./S%C3%B2l/collection.json"),
                    ],
                },
                f"{land}/collection.json": {
                    "type": "Collection",
                    "stac_version": "1.1.0",
                    "id": "land",
                    "description": "Land use.",
                    "license": "CC0-1.0",
                    "extent": {
                        "spatial": {"bbox": [[1.0, 41.0, 2.0, 42.0]]},
                        "temporal": {"interval": [["2020-01-01T00:00:00Z", None]]},
                    },
                    "links": [
                        link("root", "../catalog.json"),
                        link("parent", "../catalog.json"),
                        link("item", "./Parcel%C2%B7lari%202020.json"),
                    ],
                },
                f"{land}/Parcel%C2%B7lari%202020.json": {
                    "type": "Feature",
                    "stac_version": "1.1.0",
                    "id": "parcels",
                    "collection": "land",
                    "geometry": None,
                    "properties": {"datetime": "2020-01-01T00:00:00Z"},
                    "links": [
                        link("root", "../catalog.json"),
                        link("parent", "./collection.json"),
                        link("collection", "./collection.json"),
                    ],
                    "assets": {},
                },
            }
        )
        _, report = crawl_and_validate(ROOT, lambda: f, now=FROZEN)
        assert report.error is None
        rules = {g.rule_id for g in report.groups}
        # The fixture has no conformance declaration, so this proves rashid ran.
        assert "PTL-CNF-001" in rules
        assert not rules & {"PTL-LNK-002", "PTL-LNK-006"}

    def test_plain_stac_without_the_profile_fails_on_conformance(self):
        f = FakeFetcher(
            docs={
                ROOT: {
                    "type": "Catalog",
                    "stac_version": "1.1.0",
                    "id": "plain",
                    "description": "Plain STAC.",
                    "links": [
                        {"rel": "root", "href": "./catalog.json", "type": "application/json"}
                    ],
                }
            }
        )
        _, report = crawl_and_validate(ROOT, lambda: f, now=FROZEN)
        assert report.error is None
        rules = {g.rule_id for g in report.groups if g.tool == "rashid"}
        assert "PTL-CNF-001" in rules
        # Valid STAC: stac-node-validator has nothing to say about it.
        assert not [g for g in report.groups if g.tool == "stac-node-validator"]

    @pytest.mark.parametrize(
        ("filename", "rejected"),
        [
            ("Usos_Sòl.parquet", False),
            ("Parcel·lari.pmtiles", False),
            # The control. RFC 3987 does not allow a space, so the rule still
            # reports this href. It proves that the rule ran.
            ("Usos Sol.parquet", True),
        ],
    )
    def test_a_non_ascii_asset_href_is_valid(self, filename, rejected):
        """Issue #381: rashid 0.4.0 reported PTL-LNK-006 for an RFC 3987 href."""
        collection = "https://ex.org/land/collection.json"
        f = FakeFetcher(
            docs={
                ROOT: {
                    "type": "Catalog",
                    "stac_version": "1.1.0",
                    "id": "root",
                    "description": "A catalog with one collection.",
                    "links": [
                        {"rel": "root", "href": "./catalog.json", "type": "application/json"},
                        {
                            "rel": "child",
                            "href": "./land/collection.json",
                            "type": "application/json",
                        },
                    ],
                },
                collection: {
                    "type": "Collection",
                    "stac_version": "1.1.0",
                    "id": "land",
                    "description": "Land use.",
                    "license": "CC0-1.0",
                    "extent": {
                        "spatial": {"bbox": [[1.0, 41.0, 2.0, 42.0]]},
                        "temporal": {"interval": [["2020-01-01T00:00:00Z", None]]},
                    },
                    "links": [
                        {"rel": "root", "href": "../catalog.json", "type": "application/json"},
                        {"rel": "parent", "href": "../catalog.json", "type": "application/json"},
                    ],
                    "assets": {"data": {"href": f"./{filename}", "roles": ["data"]}},
                },
            }
        )
        _, report = crawl_and_validate(ROOT, lambda: f, now=FROZEN)
        assert report.error is None
        findings = [g for g in report.groups if g.rule_id == "PTL-LNK-006"]
        assert bool(findings) is rejected
        if rejected:
            assert filename in findings[0].examples[0]
