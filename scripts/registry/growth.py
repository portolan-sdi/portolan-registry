"""Count the registry's growth, day by day, from its Git history.

Each export commit on the main line records the catalogs, their sizes,
features, and producers. Each entry file records its submitter. The site
build reads both histories and charts one row per day.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable, Mapping
from dataclasses import astuple, dataclass, fields
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from registry.entries import CATALOG_DIR
from registry.export import EXPORT_PATH, PREFIX, current_links
from registry.history import _git
from registry.report import log


class GrowthError(Exception):
    """Raised when the Git history cannot give a complete growth count."""


@dataclass(frozen=True)
class Day:
    """The registry's totals at the end of one UTC day.

    A total is `None` before the first export that recorded it.
    """

    day: date
    catalogs: int
    submitters: int
    producers: int
    total_size_bytes: int | None
    feature_count: int | None


Links = list[dict[str, Any]]
# One change to an entry file: its name and the submitter it names, or None
# when the commit deletes it.
EntryChange = tuple[str, str | None]


def _utc_day(stamp: str) -> date:
    return datetime.fromisoformat(stamp).astimezone(UTC).date()


def export_snapshots(root: Path, ref: str = "HEAD") -> dict[date, Links]:
    """The last export of each UTC day on the main line of `ref`.

    Each link has the current field names, whichever version wrote it.
    """
    out = _git(root, "log", "--first-parent", "--format=%H %cI", ref, "--", str(EXPORT_PATH))
    commits: dict[date, str] = {}
    # Newest first, so the first commit seen on a day is its last export.
    for line in (out or "").splitlines():
        commit, _, stamp = line.strip().partition(" ")
        if commit:
            commits.setdefault(_utc_day(stamp), commit)
    snapshots = {}
    for day, commit in sorted(commits.items()):
        text = _git(root, "show", f"{commit}:./{EXPORT_PATH.as_posix()}")
        if text is None:
            raise GrowthError(f"cannot read {EXPORT_PATH} at {commit}")
        snapshots[day] = current_links(json.loads(text))
    return snapshots


def _submitter(text: str | None) -> str:
    """The casefolded `submitter_email` of an entry's text, or ""."""
    try:
        entry = yaml.safe_load(text) if text else None
    except yaml.YAMLError:
        return ""
    email = entry.get("submitter_email") if isinstance(entry, dict) else None
    return email.strip().casefold() if isinstance(email, str) and email.strip() else ""


def entry_changes(root: Path, ref: str = "HEAD") -> dict[date, list[EntryChange]]:
    """Each day's changes to the entry files on the main line of `ref`.

    A submitter is the casefolded `submitter_email`, or an empty string when
    the entry names none.
    """
    out = _git(
        root,
        "log",
        "--first-parent",
        "--diff-merges=first-parent",
        "--no-renames",
        "--name-status",
        "--reverse",
        "--format=%x00%H %cI",
        ref,
        "--",
        str(CATALOG_DIR),
    )
    changes: dict[date, list[EntryChange]] = {}
    for record in (out or "").split("\0"):
        lines = [line for line in record.splitlines() if line.strip()]
        if not lines:
            continue
        commit, _, stamp = lines[0].partition(" ")
        day = _utc_day(stamp)
        for line in lines[1:]:
            status, _, path = line.partition("\t")
            name = Path(path)
            if name.parent != CATALOG_DIR or name.suffix != ".yaml":
                continue
            if status.startswith("D"):
                changes.setdefault(day, []).append((name.name, None))
            else:
                text = _git(root, "show", f"{commit}:./{name.as_posix()}")
                changes.setdefault(day, []).append((name.name, _submitter(text)))
    return changes


def _key(link: Mapping[str, Any]) -> str:
    return str(link.get(PREFIX + "id") or link.get("href"))


def _producer_names(link: Mapping[str, Any]) -> set[str]:
    return {
        " ".join(str(p.get("name", "")).split()).casefold()
        for p in link.get(PREFIX + "producers") or []
        if isinstance(p, Mapping) and str(p.get("name", "")).strip()
    }


def _total(links: Links, field: str) -> int | None:
    values = [link[PREFIX + field] for link in links if link.get(PREFIX + field) is not None]
    return sum(int(v) for v in values) if values else None


def _day(
    day: date, links: Links, entries: Mapping[str, str], producers_now: Mapping[str, set[str]]
) -> Day:
    producers: set[str] = set()
    for link in links:
        # Exports before 2026-10-21 have no producers. Those catalogs take
        # the producers that the newest export names.
        producers |= _producer_names(link) or producers_now.get(_key(link), set())
    return Day(
        day=day,
        catalogs=len(links),
        submitters=len({email for email in entries.values() if email}),
        producers=len(producers),
        total_size_bytes=_total(links, "total_size_bytes"),
        feature_count=_total(links, "feature_count"),
    )


def daily_counts(
    snapshots: Mapping[date, Links], changes: Mapping[date, Iterable[EntryChange]]
) -> list[Day]:
    """One row per day, from the first recorded change to the last.

    A day without an export commit keeps the previous day's export. Entries
    before 2026-08-11 name no submitter. Such an entry takes the first
    submitter that a later version of the same file names.
    """
    days = sorted({*snapshots, *changes})
    if not days:
        return []
    newest = snapshots[max(snapshots)] if snapshots else []
    producers_now = {_key(link): _producer_names(link) for link in newest}
    named: dict[str, str] = {}
    for _, day_changes in sorted(changes.items()):
        for name, submitter in day_changes:
            if submitter:
                named.setdefault(name, submitter)
    links: Links = []
    entries: dict[str, str] = {}
    rows = []
    day = days[0]
    while day <= days[-1]:
        for name, submitter in changes.get(day, ()):
            if submitter is None:
                entries.pop(name, None)
            else:
                entries[name] = submitter or named.get(name, "")
        links = snapshots.get(day, links)
        rows.append(_day(day, links, entries, producers_now))
        day += timedelta(days=1)
    return rows


def _truncated(root: Path, ref: str) -> bool:
    """Whether a shallow fetch cut the history of `ref`.

    A shallow fetch of another branch marks the repository shallow, but
    leaves the history of `ref` whole.
    """
    path = (_git(root, "rev-parse", "--git-path", "shallow") or "").strip()
    shallow = root / path if path else None
    if shallow is None or not shallow.is_file():
        return False
    boundary = set(shallow.read_text().split())
    reachable = set((_git(root, "rev-list", ref) or "").split())
    return bool(boundary & reachable)


def history(root: Path, ref: str = "HEAD") -> list[Day]:
    """The daily totals of the repository at `root`.

    Returns an empty list outside a Git repository. Raises GrowthError when
    a shallow clone holds only part of the history of `ref`.
    """
    if _git(root, "rev-parse", "--git-dir") is None:
        log(f"No Git repository at {root}; the site has no growth charts")
        return []
    if _truncated(root, ref):
        raise GrowthError(
            f"{root} is a shallow clone; the growth charts need the full history "
            "(git fetch --unshallow, or fetch-depth: 0 in actions/checkout)"
        )
    return daily_counts(export_snapshots(root, ref), entry_changes(root, ref))


def to_csv(days: Iterable[Day]) -> str:
    """The daily totals as CSV, with an empty cell for a missing total."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(f.name for f in fields(Day))
    for row in days:
        writer.writerow("" if value is None else value for value in astuple(row))
    return buffer.getvalue()
