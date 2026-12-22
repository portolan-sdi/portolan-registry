#!/usr/bin/env python3
"""Set the `Catalog feedback posted` status on a pull request.

The status is `success` when the pull request adds no catalog entry, or when
the newest comment from the grader gives every entry it adds a B or better. It
is `failure` when that comment gives an entry a lower grade, and `pending` when
there is no such comment or it does not cover every entry.

A grade counts for the commit it names. It also counts for a later commit
when each entry it covers has the same path and the same catalog URL at both
commits.

The script reads the pull request through the GitHub API and never checks out
its code. An API failure ends the run with an error and sets no status, and a
required status that is absent blocks the merge.

    GITHUB_REPOSITORY=portolan-sdi/portolan-registry PR_NUMBER=429 \\
        GITHUB_TOKEN="$(gh auth token)" \\
        uv run --frozen scripts/check_catalog_feedback.py --dry-run
"""

from __future__ import annotations

import argparse
import os
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import requests
import yaml
from requests.adapters import HTTPAdapter

from registry.fetch import USER_AGENT, default_retry
from registry.report import log

CONTEXT = "Catalog feedback posted"

# nlebovits, the account that the grader posts from. The ID survives a rename,
# and nobody else can claim it.
GRADER_ID = 111617674

ENTRY_RE = re.compile(r"catalogs/[^/]+\.yaml")

# Entries are two short lines, so GitHub can pair a deleted entry with a new
# one and report a rename. Validate Catalogs reads that as a new entry too.
NEW_STATUSES = ("added", "renamed", "copied")

# B- is below a B.
PASSING_LETTERS = frozenset({"A+", "A", "A-", "B+", "B"})

# The grader ends its comment with the marker, then one metadata line for each
# entry. Each must fill its line, so a quoted reply does not count. A line
# without a readable `grade` field records no grade.
MARKER_RE = re.compile(r"^<!-- portolan-catalog-grader -->\s*$", re.MULTILINE)
METADATA_RE = re.compile(
    r"^<!-- graded-head: (?P<head>[0-9a-f]{40}); entry: (?P<entry>[^;\n]+?); "
    r"grade: (?P<letter>[A-D][+-]?|F)(?:;[^\n]*)? -->\s*$",
    re.MULTILINE,
)

TIMEOUT_SECONDS = 30

# GitHub can list the files of a new push a moment after it reports the push.
LIST_ATTEMPTS = 3
LIST_WAIT_SECONDS = 5


@dataclass(frozen=True)
class Grade:
    """One metadata line: the grader gave `entry` a letter at commit `head`."""

    head: str
    entry: str
    letter: str


class GitHub:
    """The API calls this script needs, on one repository."""

    def __init__(self, repository: str, token: str) -> None:
        self._base = f"https://api.github.com/repos/{repository}"
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": USER_AGENT,
                "X-GitHub-Api-Version": "2022-11-28",
            }
        )
        # A repeated status write has the same result, so POST can retry too.
        retry = default_retry().new(allowed_methods=frozenset({"GET", "POST"}))
        self._session.mount("https://", HTTPAdapter(max_retries=retry))

    def _list(self, path: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        url: str | None = f"{self._base}{path}?per_page=100"
        while url:
            response = self._session.get(url, timeout=TIMEOUT_SECONDS)
            response.raise_for_status()
            found.extend(response.json())
            url = response.links.get("next", {}).get("url")
        return found

    def pull(self, number: int) -> dict[str, Any]:
        response = self._session.get(f"{self._base}/pulls/{number}", timeout=TIMEOUT_SECONDS)
        response.raise_for_status()
        pull: dict[str, Any] = response.json()
        return pull

    def files(self, number: int) -> list[dict[str, Any]]:
        return self._list(f"/pulls/{number}/files")

    def comments(self, number: int) -> list[dict[str, Any]]:
        """The top-level comments. Review comments are on another endpoint."""
        return self._list(f"/issues/{number}/comments")

    def file_at(self, path: str, commit: str) -> str | None:
        """The text of a file at a commit, or None when either is absent."""
        response = self._session.get(
            f"{self._base}/contents/{quote(path)}",
            params={"ref": commit},
            headers={"Accept": "application/vnd.github.raw+json"},
            timeout=TIMEOUT_SECONDS,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.content.decode("utf-8", errors="replace")

    def set_status(self, commit: str, state: str, description: str, target_url: str) -> None:
        response = self._session.post(
            f"{self._base}/statuses/{commit}",
            json={
                "context": CONTEXT,
                "state": state,
                "description": description,
                "target_url": target_url,
            },
            timeout=TIMEOUT_SECONDS,
        )
        response.raise_for_status()


def grade_text(comment: dict[str, Any]) -> str | None:
    """What follows the marker in a grader comment, or None for any other comment."""
    if (comment.get("user") or {}).get("id") != GRADER_ID:
        return None
    body = comment.get("body") or ""
    marker = MARKER_RE.search(body)
    return None if marker is None else body[marker.end() :]


def parse_grades(comment: dict[str, Any]) -> set[Grade]:
    """The grades a comment records. Empty unless the grader wrote it."""
    text = grade_text(comment) or ""
    return {Grade(m["head"], m["entry"], m["letter"]) for m in METADATA_RE.finditer(text)}


def catalog_url(text: str | None) -> str | None:
    """The root catalog URL in an entry file, or None when it has none."""
    if text is None:
        return None
    try:
        entry = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError):
        # PyYAML raises a plain ValueError for an impossible date.
        return None
    url = entry.get("url") if isinstance(entry, dict) else None
    return url if isinstance(url, str) and url else None


def same_url(github: GitHub, entry: str, graded: str, head: str) -> bool:
    """Whether an entry names the same catalog at the graded commit and now."""
    before = catalog_url(github.file_at(entry, graded))
    return before is not None and before == catalog_url(github.file_at(entry, head))


def letters(
    github: GitHub, grades: set[Grade], entries: list[str], head: str
) -> dict[str, set[str]] | None:
    """The letters that one comment gives each new entry, or None if it misses one.

    An entry has more than one letter only when the comment contradicts itself.
    """
    if not set(entries) <= {grade.entry for grade in grades}:
        return None
    found = {
        entry: {
            grade.letter
            for grade in grades
            if grade.entry == entry
            and (grade.head == head or same_url(github, entry, grade.head, head))
        }
        for entry in entries
    }
    return found if all(found.values()) else None


def read_pull(github: GitHub, number: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The pull request and its complete list of changed files.

    Raises when the list stays incomplete, because a missing file can be a new
    entry. The API lists at most 3,000 files. Each attempt reads both sides
    again, because a push can change either one between the two calls.
    """
    for attempt in range(LIST_ATTEMPTS):
        if attempt:
            time.sleep(LIST_WAIT_SECONDS)
        pull = github.pull(number)
        files = github.files(number)
        if len(files) == pull["changed_files"]:
            return pull, files
    raise RuntimeError(f"PR #{number} lists {len(files)} of {pull['changed_files']} files")


def evaluate(github: GitHub, pull: dict[str, Any], files: list[dict[str, Any]]) -> tuple[str, str]:
    """The state and the description for the pull request's head commit."""
    head = pull["head"]["sha"]
    entries = sorted(
        f["filename"]
        for f in files
        if f["status"] in NEW_STATUSES and ENTRY_RE.fullmatch(f["filename"])
    )
    if not entries:
        return "success", "This pull request adds no catalog."
    log(f"New entries: {', '.join(entries)}")
    # Only the newest grade comment counts. An older one must not pass a catalog
    # when a newer grade is lower, partial, or unreadable. The grader can edit
    # an old comment, so the last change sets the order.
    graded = [c for c in github.comments(pull["number"]) if grade_text(c) is not None]
    newest = max(graded, key=lambda c: c["updated_at"], default=None)
    if newest is None:
        return "pending", "Waiting for a grade that covers each new catalog."
    grades = parse_grades(newest)
    if not grades:
        return "pending", "The newest grade comment has no readable grade field."
    found = letters(github, grades, entries, head)
    if found is None:
        return "pending", "The newest grade comment does not cover each new catalog."
    log(f"Graded by {newest.get('html_url')}: {found}")
    low = [entry for entry in entries if not found[entry] <= PASSING_LETTERS]
    if low:
        return "failure", f"{len(low)} of {len(entries)} new catalogs graded below B."
    return "success", "Each new catalog has a B or better."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="Print the status without setting it."
    )
    args = parser.parse_args(argv)

    github = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
    number = int(os.environ["PR_NUMBER"])

    pull, files = read_pull(github, number)
    if pull["state"] != "open" and not args.dry_run:
        log(f"PR #{number} is {pull['state']}; nothing to report")
        return 0
    head = pull["head"]["sha"]
    state, description = evaluate(github, pull, files)
    log(f"PR #{number} at {head}: {state}. {description}")
    if args.dry_run:
        return 0

    # A push during the evaluation starts its own run, and that run decides.
    current = github.pull(number)["head"]["sha"]
    if current != head:
        log(f"PR #{number} moved to {current}; the newer run decides")
        return 0
    github.set_status(head, state, description, os.environ.get("RUN_URL", ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
