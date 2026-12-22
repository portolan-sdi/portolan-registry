#!/usr/bin/env python3
"""Check registered catalogs nightly and update their validation status.

Failed checks change `valid` to `stale`, then `removed` after 30 days without
a passing check. A passing check restores `valid`. Checks fail when a catalog
cannot be fetched. For deprecated catalogs, validator errors also count as
failures. See `registry.status.passes`.

For catalogs that are not deprecated, validation errors leave the status
unchanged. The run records the first detection of each failure in
`portolan_registry:stac_invalid_since` and logs new failures. On
`DIGEST_WEEKDAY`, each submitter receives one email listing their catalogs
with validation errors.

    uv run --frozen scripts/revalidate_all.py
    uv run --frozen scripts/revalidate_all.py --no-notify --output -
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from registry.coverage import (
    COVERAGE_PATH,
    build_coverage_export,
    check_coverage_safe,
    coverage_changed,
    coverage_path_for,
    load_coverage,
    write_coverage,
)
from registry.crawl import CrawlResult
from registry.entries import CATALOG_DIR, Deprecation, deprecation, entry_paths, load_entry
from registry.export import (
    EXPORT_PATH,
    ExportRefused,
    apply_entry_fields,
    build_export,
    check_export_safe,
    check_no_vanished_fields,
    export_changed,
    load_links,
    load_state,
    write_export,
)
from registry.fetch import HttpFetcher
from registry.history import first_registered, last_changed
from registry.notify import (
    DIGEST_WEEKDAY,
    FailingCatalog,
    send_stale_notification,
    send_validation_failure_notification,
)
from registry.report import log
from registry.source import check_and_log
from registry.status import parse_timestamp, passes, update_status
from registry.validators import (
    ValidationReport,
    crawl_and_validate,
    log_validation,
    settle_stac_invalid_since,
    settle_stac_valid,
)


def still_removed(path: Path, current_state: dict[str, Any]) -> bool:
    """Return whether the run skips the catalog of the entry at `path`.

    A removed catalog stays removed until it is re-submitted: a pull request
    changes its entry file after its last check. The last check of a removed
    catalog is the run that removed it, because later runs skip it. If Git or
    the state has no date, the run skips the catalog.
    """
    if current_state.get("status") != "removed":
        return False
    changed = parse_timestamp(last_changed(path))
    checked = parse_timestamp(current_state.get("last_validated"))
    if changed is not None and checked is not None and changed > checked:
        log("  Re-checking: the entry changed after the catalog was removed")
        return False
    log("  Skipping: Already removed")
    return True


def validation_failure(report: ValidationReport) -> str:
    """Describe the validation errors for a deprecated catalog.

    Call this when `report.passed` is `False`, so the report contains at
    least one finding.
    """
    rules = ", ".join(f"{g.tool} {g.rule_id}" for g in report.groups)
    return f"Deprecated catalog failed validation: {rules}"


def send_validation_digest(
    failing: list[tuple[str | None, FailingCatalog]], *, enabled: bool
) -> None:
    """Group catalogs by submitter and send one validation email to each."""
    by_submitter: dict[str | None, list[FailingCatalog]] = {}
    for submitter_email, catalog in failing:
        by_submitter.setdefault(submitter_email, []).append(catalog)
    for submitter_email, failing_catalogs in by_submitter.items():
        send_validation_failure_notification(submitter_email, failing_catalogs, enabled=enabled)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=str(EXPORT_PATH))
    parser.add_argument("--catalog-dir", default=str(CATALOG_DIR))
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Never send submitter email. Use for manual and test runs.",
    )
    args = parser.parse_args(argv)

    output = Path(args.output)
    if args.output != "-" and output.name == COVERAGE_PATH.name:
        parser.error(f"--output names the catalog export; it cannot be named {COVERAGE_PATH.name}")

    now = datetime.now(UTC)
    paths = entry_paths(Path(args.catalog_dir))
    state = load_state(EXPORT_PATH)
    expected_ids = {p.stem for p in paths}
    previous_coverage = load_coverage(COVERAGE_PATH)
    previous_links = load_links(EXPORT_PATH)

    newly_stale: list[tuple[str, dict[str, Any], str, Deprecation]] = []
    failing: list[tuple[str | None, FailingCatalog]] = []
    newly_failing: list[str] = []
    crawled: dict[str, CrawlResult] = {}

    for path in paths:
        catalog_id = path.stem
        log(f"\n=== Re-validating {catalog_id} ===")
        entry = load_entry(path)
        state_of_entry = deprecation(entry)

        url = entry.get("url")
        if not url:
            log("  Skipping: Missing URL")
            continue

        current_state = state.get(
            catalog_id,
            {
                "status": "valid",
                "last_validated": None,
                "stale_since": None,
                "failure_reason": None,
            },
        )

        if still_removed(path, current_state):
            continue

        previous_status = current_state.get("status", "valid")

        # The validators publish `stac_valid` and leave the status alone. The
        # status follows whether the catalog answers. Most registered
        # catalogs predate the validators, and the gate holds new entries to
        # them first.
        try:
            result, report = crawl_and_validate(url, HttpFetcher, now=now)
        except Exception as e:
            failure_reason = str(e)
            log(f"  FAILED: {failure_reason}")
            state[catalog_id] = update_status(
                current_state,
                passed=False,
                failure_reason=failure_reason,
                now=now,
            )
            if previous_status == "valid" and state[catalog_id]["status"] == "stale":
                newly_stale.append((catalog_id, entry, failure_reason, state_of_entry))
            continue

        log_validation(report)
        settle_stac_valid(result, url, previous_links.get(catalog_id))
        if settle_stac_invalid_since(
            result, report.passed, url, previous_links.get(catalog_id), now=now
        ):
            rules = ", ".join(f"{g.tool} {g.rule_id}" for g in report.groups)
            newly_failing.append(f"{catalog_id}: {rules}")
        # Deprecated catalogs receive a stale notification instead.
        if report.passed is False and not state_of_entry.deprecated:
            failing.append(
                (
                    entry.get("submitter_email"),
                    FailingCatalog(
                        catalog_id,
                        url,
                        report.groups,
                        result["validation"]["stac_invalid_since"],
                        result.get("title"),
                    ),
                )
            )
        check_and_log(result, entry, previous_links.get(catalog_id))
        result["id"] = catalog_id
        # A shallow clone cannot see the add commit. Keep the date already
        # published rather than moving the catalog's registration to today.
        result["first_registered"] = first_registered(path) or previous_links.get(
            catalog_id, {}
        ).get("portolan_registry:first_registered")
        crawled[catalog_id] = result
        log(f"  OK: {result['title']} ({result['collection_count']} collections)")
        passed = passes(deprecated=state_of_entry.deprecated, stac_valid=report.passed)
        if passed is None:
            log("  No validation result; keeping the catalog's current status and failure date")
            state[catalog_id] = dict(current_state)
            continue
        rejected = None if passed else validation_failure(report)
        if rejected:
            log(f"  FAILED: {rejected}")
        state[catalog_id] = update_status(
            current_state, passed=passed, failure_reason=rejected, now=now
        )
        if rejected and previous_status == "valid" and state[catalog_id]["status"] == "stale":
            newly_stale.append((catalog_id, entry, rejected, state_of_entry))

    if newly_stale:
        log(f"\n=== {len(newly_stale)} newly stale catalog(s) ===")
        for catalog_id, entry, failure_reason, state_of_entry in newly_stale:
            send_stale_notification(
                catalog_id,
                submitter_email=entry.get("submitter_email"),
                url=entry.get("url", "unknown"),
                failure_reason=failure_reason,
                deprecated=state_of_entry.deprecated,
                superseded_by=state_of_entry.superseded_by,
                enabled=not args.no_notify,
            )

    if newly_failing:
        log(f"\n=== New validation failures: {len(newly_failing)} ===")
        for line in newly_failing:
            log(f"  {line}")

    if failing and now.weekday() == DIGEST_WEEKDAY:
        log(f"\n=== Weekly validation emails: {len(failing)} catalogs with errors ===")
        send_validation_digest(failing, enabled=not args.no_notify)

    catalogs = []
    for catalog_id, result in crawled.items():
        catalog_state = state.get(catalog_id, {})
        result["status"] = catalog_state.get("status", "valid")
        result["last_validated"] = catalog_state.get("last_validated")
        result["stale_since"] = catalog_state.get("stale_since")
        result["failure_reason"] = catalog_state.get("failure_reason")
        catalogs.append(result)

    # Carry forward catalogs we did not crawl this run, refreshing only their
    # status. Rebuilding them as empty entries would drop their counts and
    # extent, removing them from the registry map for being briefly offline.
    carried = []
    for path in paths:
        catalog_id = path.stem
        if catalog_id in crawled:
            continue
        link = dict(previous_links.get(catalog_id) or {})
        catalog_state = state.get(catalog_id, {})
        if not link:
            entry = load_entry(path)
            link = {
                "rel": "child",
                "href": entry.get("url"),
                "type": "application/json",
                "title": catalog_id,
                "portolan_registry:id": catalog_id,
                "portolan_registry:collection_count": 0,
                # Never crawled and with no previous link to carry, so nothing
                # here was measured. Null and the partial flag say that; a zero
                # would claim an empty catalog.
                "portolan_registry:feature_count": None,
                "portolan_registry:feature_count_collections": 0,
                "portolan_registry:item_count": None,
                "portolan_registry:total_size_bytes": None,
                "portolan_registry:total_size_partial": True,
                "portolan_registry:assets_without_size": None,
                "portolan_registry:counts_partial": True,
                # Never crawled, so no collection's interval was read.
                "portolan_registry:temporal_extent": None,
                # Never crawled, so nothing read its links either. False is
                # what the export publishes for an unmeasured document
                # signal. Null is what it publishes for a validation that
                # never ran.
                "portolan_registry:stac_valid": None,
                "portolan_registry:validation_scope": None,
                "portolan_registry:stac_invalid_since": None,
                "portolan_registry:has_agents_md": False,
                "portolan_registry:has_readme": False,
                # Never crawled, so no providers were read. Null and empty
                # are what the export publishes when providers say nothing.
                "portolan_registry:kind": None,
                "portolan_registry:producers": [],
                "portolan_registry:processors": [],
                "portolan_registry:host": None,
                # Never crawled, so no root link was read.
                "portolan_registry:vcs": None,
                "portolan_registry:issues": None,
            }
        link["portolan_registry:status"] = catalog_state.get("status", "removed")
        link["portolan_registry:last_validated"] = catalog_state.get("last_validated")
        link["portolan_registry:stale_since"] = catalog_state.get("stale_since")
        link["portolan_registry:failure_reason"] = catalog_state.get("failure_reason")
        carried.append(link)

    export = build_export(catalogs, now=now, extra_links=carried)
    apply_entry_fields(export, Path(args.catalog_dir), previous_links)

    carried_coverage = [
        previous_coverage[catalog_id]
        for catalog_id in sorted(expected_ids - crawled.keys())
        if catalog_id in previous_coverage
    ]
    carried_coverage.extend(
        {"id": catalog_id, "collection_count": 0, "collections": []}
        for catalog_id in sorted(expected_ids - crawled.keys() - previous_coverage.keys())
    )
    coverage = build_coverage_export(
        list(crawled.values()), now=now, extra_catalogs=carried_coverage
    )

    try:
        check_export_safe(
            export,
            expected_ids=expected_ids,
            previous_state=load_state(EXPORT_PATH),
        )
        check_no_vanished_fields(export, previous_links, crawled=crawled)
        check_coverage_safe(coverage, expected_ids=expected_ids)
    except ExportRefused as e:
        log(f"\n=== REFUSING TO WRITE EXPORT: {e} ===")
        return 1

    if args.output == "-":
        json.dump(export, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        coverage_output = coverage_path_for(output)
        changed = export_changed(export, output) or coverage_changed(coverage, coverage_output)
        if not changed:
            log("\n=== No change beyond timestamps; left exports untouched ===")
            return 0
        write_export(export, output)
        write_coverage(coverage, coverage_output)
        log(f"\n=== Generated {output} and {coverage_output} with {export['count']} catalog(s) ===")

    counts = {"valid": 0, "stale": 0, "removed": 0}
    for st in state.values():
        counts[st.get("status", "valid")] = counts.get(st.get("status", "valid"), 0) + 1
    log(
        f"\nStatus summary: {counts['valid']} valid, "
        f"{counts['stale']} stale, {counts['removed']} removed"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
