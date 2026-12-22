#!/usr/bin/env python3
"""Validate changed registry entries in a pull request.

Reads the list of changed files (one path per line) and, for each one that is
a catalog entry, checks the URL shape, validates the submitter address, rejects
duplicates, crawls the catalog, and validates a mirror of its metadata with
rashid and stac-node-validator (registry.validators).

The validators gate a new entry only. An entry is new when the registry has
not published it, has removed it, or published it at another URL. A removed
entry that stays deprecated at its published URL is not new, because the
deprecation does not bring it back (#234). 8 of 13
registered catalogs failed rashid in an August 2026 run, so a change to an
existing entry reports what the validators find and does not fail on it. The
nightly re-validation publishes the same result as
`portolan_registry:stac_valid`.

    uv run --frozen scripts/validate_entries.py --changed-file changed.txt

Pass `--report` to also write the outcome as JSON. The pull request gate runs
on `pull_request`, so on a fork it holds a read-only token and cannot report a
failure itself; it hands this file to the notifier over an artifact instead.
Each error in the report names who acts and the next step.
"""

from __future__ import annotations

import argparse
import json
import re
import traceback
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import requests

from registry.contacts import validate_submitter_email
from registry.entries import (
    CATALOG_DIR,
    deprecation,
    entry_paths,
    load_entries,
    load_entry,
    normalize_url,
)
from registry.export import EXPORT_PATH, load_links, load_state
from registry.fetch import HttpFetcher, NotJson
from registry.history import Deletion, deletions, entry_at, url_at
from registry.mirror import MirrorSource
from registry.report import log
from registry.source import check_links
from registry.validators import FETCH_TOOL, crawl_and_validate

APPROVAL_STEP = (
    "A maintainer with the admin or maintain role must approve the head "
    "commit of this pull request. Fix any other errors first, because a new "
    "commit needs a new approval."
)

PUSH_STEP = "Then push the change to this pull request. The push runs this check again."

RERUN_STEP = (
    "A change to the hosted catalog does not start this check. To run it again, "
    "the pull request author pushes a commit, or closes and reopens the pull request."
)

# A bot owns the pull request and the branch of a web-form submission, so the
# submitter can neither push nor reopen.
RESUBMIT_STEP = (
    "Then submit the catalog again at https://www.portolan-sdi.org/registry. "
    "A maintainer closes this pull request."
)


class Actor(StrEnum):
    """Who can clear an error."""

    PUBLISHER = "Catalog publisher"
    SUBMITTER = "Submitter"
    EITHER = "Submitter or maintainer"
    MAINTAINER = "Maintainer"


@dataclass(frozen=True)
class EntryError:
    """One problem that fails the check, who acts on it, and what they do.

    `fix` says how to clear the problem. `next_step` adds how to run the check
    again. `web_step` replaces the whole step for a web-form submitter, who
    cannot rename the entry file.
    """

    message: str
    actor: Actor
    fix: str
    web_step: str | None = None

    def next_step(self, *, web_form: bool = False) -> str:
        if self.actor is Actor.MAINTAINER:
            return self.fix
        if web_form and self.web_step:
            return self.web_step
        if web_form:
            step = f"{self.fix} {RESUBMIT_STEP}"
        else:
            step = f"{self.fix} {PUSH_STEP if self.actor is Actor.SUBMITTER else RERUN_STEP}"
        if self.actor is Actor.EITHER:
            step += " If the same error returns, ask a maintainer in this pull request."
        return step


REMOVAL_FORM = (
    "https://github.com/portolan-sdi/portolan-registry/issues/new?template=catalog-removal.yml"
)

# Matches schema/entry.schema.json.
REASON_MAX = 300

# The filename without its extension is the registry ID. IDs cannot change
# or be reused for another catalog (#242).
STEM_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

# IDs that say nothing about the catalog. Only an exact match counts. The
# registry page on portolan-sdi.org holds a copy for earlier feedback.
GENERIC_IDS = frozenset(
    """
    api catalog catalogs collection collections data dataset datasets default
    dev example geodata geospatial home index latest main master my-catalog
    prod production public root stac stac-catalog staging test untitled v1 v2 v3
    """.split()
)

# A proposal made only of these words and generic IDs is no clearer.
WEAK_WORDS = GENERIC_IDS | {"assets", "files", "heads", "my", "open", "portolan", "refs", "the"}

# A longer candidate is a sentence, not a clear ID.
PROPOSAL_MAX = 50

# A STAC Browser route that loads a catalog from another host, such as
# `#/external/<host>/<path>`. A tool route can come before it.
BROWSER_EXTERNAL_RE = re.compile(r"^/(?:(?:search|validation|management/[\w-]+)/)?external/(.+)$")


def fragment_error(url: str) -> str | None:
    """Return the error for a URL with a `#` fragment, or None if it has none.

    A server never receives the fragment, so such a URL cannot name a catalog
    file. A STAC Browser link puts the catalog address in the fragment. For
    that link, the error names the direct URL.
    """
    if "#" not in url:
        return None
    fragment = urlsplit(url).fragment.split("?", 1)[0]
    match = BROWSER_EXTERNAL_RE.match(fragment)
    if match:
        target = match.group(1)
        direct = target if target.startswith(("http://", "https://")) else f"https://{target}"
        return (
            f"'url' is a STAC Browser link, not the catalog file. Set 'url' to {direct}. "
            "A server never receives the part after '#', so the link returns the browser page."
        )
    return (
        "'url' contains '#'. Remove '#' and the text after it. "
        "A server never receives that part, so the URL cannot name a catalog file."
    )


def read_paths(listing: Path) -> list[Path]:
    """The paths in `listing`, one per line. Blank lines do not count."""
    with open(listing) as f:
        return [Path(line.strip()) for line in f if line.strip()]


def changed_entries(changed_file: Path) -> list[Path]:
    """Existing paths listed in `changed_file`."""
    return [p for p in read_paths(changed_file) if p.exists()]


def deleted_entries(changed_file: Path) -> list[EntryError]:
    """One error for each path in `changed_file` that no longer exists.

    The gate lists every changed entry, deleted ones too. Without this check
    a deletion leaves nothing to validate, and an empty run reports success.
    To remove a catalog on request, delete its entry file. A maintainer must
    review the request and approve the pull request's head commit.
    """
    return [
        EntryError(
            f"{p}: This pull request deletes an entry, which removes the catalog "
            "from the registry. You cannot reuse its ID for another catalog. "
            f"If there is no removal request yet, open one: {REMOVAL_FORM}",
            Actor.MAINTAINER,
            APPROVAL_STEP,
        )
        for p in read_paths(changed_file)
        if not p.exists()
    ]


def modified_entries(changed_file: Path, added_file: Path) -> list[EntryError]:
    """One error for each current entry that the pull request changes.

    An edit can point another party's catalog at a new URL or address. So
    only a new file passes without review. `added_file` lists the new files.
    """
    added = {p.resolve() for p in read_paths(added_file)}
    return [
        EntryError(
            f"{p}: This pull request changes a current entry.", Actor.MAINTAINER, APPROVAL_STEP
        )
        for p in changed_entries(changed_file)
        if p.resolve() not in added
    ]


def url_holders(catalog_dir: Path) -> dict[str, set[str]]:
    """Map each normalized URL to the entry files in `catalog_dir` that hold it.

    Keep a set, not one file per URL. A pull request that adds a duplicate
    puts two files on one URL. A map that keeps one of them hides the
    duplicate whenever the new file's name sorts last.
    """
    holders: dict[str, set[str]] = {}
    for cid, entry in load_entries(catalog_dir).items():
        url = entry.get("url")
        if isinstance(url, str) and url:
            holders.setdefault(normalize_url(url), set()).add(f"{cid}.yaml")
    return holders


def _url_of(path: Path) -> str | None:
    """Return the entry's normalized URL, or `None` if it has no URL."""
    url = load_entry(path).get("url")
    return normalize_url(url) if isinstance(url, str) and url else None


def propose_id(url: str, taken: Set[str]) -> str | None:
    """Return a clear registry ID for the catalog at `url`, or `None`.

    The candidates are the root's `id` and `title`, then the directories of the
    URL from last to first. `taken` holds the IDs that the registry has or had.
    """
    try:
        root = HttpFetcher().get_json(url)
    except Exception as e:
        # check_entry reports the failure. The URL can still give a proposal.
        log(f"  Could not read {url} to propose an ID: {e}")
        root = None
    if not isinstance(root, dict):
        root = {}
    directories = unquote(urlsplit(url).path).split("/")[:-1]
    for text in (root.get("id"), root.get("title"), *reversed(directories)):
        # A URL in a title makes no clear ID. Neither does a word that loses
        # its non-ASCII letters.
        if not isinstance(text, str) or "://" in text or not text.isascii():
            continue
        candidate = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
        # Three letters in a row rule out a version, a date, and `s3`. A long
        # hexadecimal run is a hash or a UUID.
        if (
            len(candidate) <= PROPOSAL_MAX
            and re.search(r"[a-z]{3}", candidate)
            and not re.search(r"[0-9a-f]{16}", candidate.replace("-", ""))
            and not set(candidate.split("-")) <= WEAK_WORDS
            and candidate not in taken
        ):
            return candidate
    return None


def generic_id_error(path: Path, taken: Set[str]) -> EntryError:
    """Return the error for a new entry whose ID is in `GENERIC_IDS`."""
    url = load_entry(path).get("url")
    # A URL with a fragment names a web page, not the catalog.
    proposal = propose_id(url, taken) if isinstance(url, str) and "#" not in url else None
    clearer = (
        f"such as '{proposal}'"
        if proposal
        else "one that names the publisher or the data, such as 'city-of-example-parcels'"
    )
    return EntryError(
        f"{path}: '{path.stem}' is too generic for a registry ID. "
        "You cannot change the ID after the pull request merges.",
        Actor.SUBMITTER,
        f"Rename the file to a clearer ID, {clearer}.",
        web_step=f"Choose a clearer ID for the form, {clearer}. {RESUBMIT_STEP}",
    )


def id_errors(
    changed_file: Path,
    added_file: Path,
    *,
    catalog_dir: Path,
    holders: Mapping[str, set[str]],
    base_ref: str | None,
    maintainer_approved: bool,
) -> list[EntryError]:
    """Return an error for each new entry with an invalid registry ID (#242).

    An ID is the filename without its extension and must match `STEM_RE`.
    The other rules read Git history at `base_ref`, the branch the pull
    request merges into. Commits inside the pull request do not register an
    ID, so they cannot retire one.

    - Renames fail even with maintainer approval. The workflow lists paths
      with `--no-renames`, so a rename appears as a deletion and an addition.
      If the added file uses the deleted file's URL at `base_ref`, the change
      is a rename.
    - If the registry deleted an entry at the same path, the new entry fails
      unless a maintainer approves re-registration of the same catalog at the
      same URL.
    - If the registry deleted an entry with the same URL under another ID,
      the new entry fails even with approval. The catalog keeps its old ID.
      The rule stays quiet when another current entry holds the URL, because
      the duplicate URL check reports that. It also stays quiet when the old
      ID's newest deletion held another URL, because no ID is left to name.
    - A generic ID fails even with approval (#362). A catalog that must keep
      an old ID does not get this error, because IDs cannot change.

    `holders` maps each URL to the current entry files that hold it, from
    `url_holders`. Without `base_ref`, only the
    `STEM_RE` and generic ID rules run.
    """
    added = [p for p in read_paths(added_file) if p.exists()]
    if base_ref is None:
        log("No base ref. Skipping the registry ID history rules.")

    renamed_from: dict[str, Path] = {}
    by_stem: dict[str, Deletion] = {}
    by_url: dict[str, Deletion] = {}
    if base_ref is not None:
        for path in read_paths(changed_file):
            if path.exists():
                continue
            old_url = url_at(base_ref, path)
            if old_url:
                renamed_from[normalize_url(old_url)] = path
        # Newest first, so setdefault keeps the newest deletion of each.
        for deletion in deletions(base_ref, catalog_dir):
            by_stem.setdefault(deletion.stem, deletion)
            if deletion.url:
                by_url.setdefault(normalize_url(deletion.url), deletion)

    taken = {p.stem for p in entry_paths(catalog_dir)} | by_stem.keys()
    errors = []
    for path in added:
        if not STEM_RE.match(path.stem):
            errors.append(
                EntryError(
                    f"{path}: '{path.stem}' is not a valid registry ID. "
                    "Use lowercase letters and digits, with single hyphens between "
                    "groups, such as 'city-of-example-parcels'. "
                    "You cannot change the ID after the pull request merges.",
                    Actor.SUBMITTER,
                    "Rename the file to a valid ID.",
                )
            )
            continue

        url = _url_of(path)
        old = renamed_from.get(url) if url else None
        if old is not None:
            errors.append(
                EntryError(
                    f"{path}: This pull request renames '{old.stem}' to '{path.stem}'. "
                    "Registry IDs cannot change.",
                    Actor.SUBMITTER,
                    f"Keep {old.name}. "
                    "To change the display title, update the title in your catalog.",
                )
            )
            continue

        gone = by_stem.get(path.stem)
        if gone is not None and url and gone.url and normalize_url(gone.url) == url:
            if maintainer_approved:
                log(
                    f"{path}: A maintainer approved re-registration of "
                    f"'{path.stem}' at the same URL."
                )
                continue
            errors.append(
                EntryError(
                    f"{path}: Commit {gone.commit[:12]} removed registry ID "
                    f"'{path.stem}'. This entry uses the same URL to register "
                    "the same catalog again.",
                    Actor.MAINTAINER,
                    APPROVAL_STEP,
                )
            )
            continue

        owner = by_url.get(url) if url else None
        if (
            url is not None
            and owner is not None
            and by_stem.get(owner.stem) is owner
            and not (catalog_dir / f"{owner.stem}.yaml").exists()
            # The added entry holds its own URL. Ask about the others only.
            and not holders.get(url, set()) - {path.name}
        ):
            errors.append(
                EntryError(
                    f"{path}: This URL belonged to registry ID '{owner.stem}', which "
                    f"commit {owner.commit[:12]} removed. Registry IDs cannot change.",
                    Actor.SUBMITTER,
                    f"To register this catalog again, name the file {owner.stem}.yaml.",
                    # The form refuses a generic ID, and the old one can be generic.
                    web_step="Ask a maintainer in this pull request to rename the file "
                    f"to {owner.stem}.yaml.",
                )
            )
        elif url and holders.get(url, set()) - {path.name}:
            # The duplicate URL check reports this entry. It needs no other ID.
            continue
        elif path.stem in GENERIC_IDS:
            errors.append(generic_id_error(path, taken))
        elif gone is not None:
            errors.append(
                EntryError(
                    f"{path}: Registry ID '{path.stem}' belonged to another catalog, "
                    f"which commit {gone.commit[:12]} removed. "
                    "You cannot reuse an ID for another catalog.",
                    Actor.SUBMITTER,
                    "Choose a different filename.",
                    web_step="If you entered this ID on the form, choose another one. Otherwise, "
                    f"change the `id` in the root catalog. {RESUBMIT_STEP} If you cannot "
                    "change the `id`, ask a maintainer to rename the file"
                    " in this pull request.",
                )
            )
    return errors


def _successor_errors(
    path: Path,
    successor: object,
    entries: Mapping[str, Mapping[str, Any]],
    state: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Return errors for the `superseded_by` value of one deprecated entry."""
    if not isinstance(successor, str) or not STEM_RE.match(successor):
        return [
            f"{path}: 'superseded_by' must be a registry ID, such as 'city-of-example-parcels'."
        ]
    if successor == path.stem:
        return [f"{path}: 'superseded_by' names this entry. Use the ID of the replacement catalog."]
    if successor not in entries:
        return [
            f"{path}: 'superseded_by' names '{successor}', which has no entry file in "
            "catalogs/. Register the replacement first or in the same pull request."
        ]

    # Follow the replacement chain to check for cycles.
    seen = [path.stem]
    current: str | None = successor
    while current is not None:
        if current in seen:
            chain = " -> ".join([*seen, current])
            return [
                f"{path}: 'superseded_by' forms a cycle: {chain}. "
                "Update the replacement IDs so the chain ends at a different catalog."
            ]
        seen.append(current)
        current = deprecation(dict(entries.get(current, {}))).superseded_by

    if deprecation(dict(entries[successor])).deprecated:
        log(f"  Warning: replacement catalog '{successor}' is also deprecated")
    if state.get(successor, {}).get("status") == "removed":
        log(f"  Warning: replacement catalog '{successor}' has status 'removed' in the export")
    return []


def _entry_deprecation_errors(
    path: Path,
    *,
    added: set[Path],
    entries: Mapping[str, Mapping[str, Any]],
    base_ref: str | None,
    state: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Check deprecation fields in an added or modified entry."""
    entry = load_entry(path)
    flag = entry.get("deprecated")
    if "deprecated" in entry and not isinstance(flag, bool):
        return [f"{path}: 'deprecated' must be true or false."]
    extras = [k for k in ("superseded_by", "deprecated_reason") if k in entry]
    if extras and flag is not True:
        return [
            f"{path}: Use {' and '.join(repr(k) for k in extras)} only with 'deprecated: true'."
        ]
    if flag is not True:
        return []
    if path.resolve() in added:
        return [
            f"{path}: A new entry cannot be deprecated. Register the catalog first, "
            "then deprecate it in a separate pull request."
        ]

    errors = []
    reason = entry.get("deprecated_reason")
    if "deprecated_reason" in entry and (
        not isinstance(reason, str) or not 1 <= len(reason) <= REASON_MAX
    ):
        errors.append(
            f"{path}: 'deprecated_reason' must be text with 1 to {REASON_MAX} characters."
        )
    if "superseded_by" in entry:
        errors.extend(_successor_errors(path, entry["superseded_by"], entries, state))

    base = entry_at(base_ref, path) if base_ref else None
    if base is not None and not deprecation(base).deprecated:
        old_url, new_url = base.get("url"), entry.get("url")
        if (
            isinstance(old_url, str)
            and isinstance(new_url, str)
            and normalize_url(old_url) != normalize_url(new_url)
        ):
            errors.append(
                f"{path}: This pull request deprecates the entry and changes its URL. "
                "Submit the deprecation and URL change in separate pull requests."
            )
    return errors


def deprecation_errors(
    changed_file: Path,
    added_file: Path | None,
    *,
    catalog_dir: Path,
    base_ref: str | None,
    state: Mapping[str, Mapping[str, Any]],
) -> list[EntryError]:
    """Check deprecation fields and replacement references in changed entries.

    - `superseded_by` and `deprecated_reason` require `deprecated: true`.
    - Replacement IDs must exist in the proposed catalog entries. References
      cannot point to the same entry or form a cycle.
    - New entries cannot be deprecated.
    - Deprecation and URL changes require separate pull requests. This check
      requires `base_ref`.
    - An entry cannot be deleted while another entry names it as a replacement.

    Maintainer approval does not bypass these checks.
    """
    entries = load_entries(catalog_dir)
    added = {p.resolve() for p in read_paths(added_file)} if added_file else set()
    messages: list[str] = []
    for path in changed_entries(changed_file):
        messages.extend(
            _entry_deprecation_errors(
                path, added=added, entries=entries, base_ref=base_ref, state=state
            )
        )

    for path in read_paths(changed_file):
        if path.exists():
            continue
        referrers = sorted(
            cid for cid, entry in entries.items() if entry.get("superseded_by") == path.stem
        )
        if referrers:
            verb = "names" if len(referrers) == 1 else "name"
            messages.append(
                f"{path}: {', '.join(repr(r) for r in referrers)} {verb} '{path.stem}' in "
                "'superseded_by'. Update or remove those references before deleting this entry."
            )
    return [
        EntryError(message, Actor.SUBMITTER, "Correct the entry as this error says.")
        for message in messages
    ]


def is_new_entry(
    catalog_id: str,
    url: str,
    published: Mapping[str, Mapping[str, Any]],
    *,
    deprecated: bool = False,
) -> bool:
    """True when the validators gate this entry. See the module docstring.

    A removed catalog that an edit brings back counts as new. A deprecated
    one does not come back that way. The publish run keeps a deprecated
    catalog removed until it passes validation. So an edit that keeps a
    removed entry deprecated at its URL is not a re-registration (#234).
    """
    link = published.get(catalog_id)
    if not link:
        return True
    if link.get("portolan_registry:status") == "removed" and not deprecated:
        return True
    href = link.get("href")
    return not href or normalize_url(href) != normalize_url(url)


def check_entry(
    path: Path,
    *,
    existing_urls: Mapping[str, set[str]],
    state: dict[str, dict[str, Any]],
    source_factory: Callable[[], MirrorSource],
    published: Mapping[str, Mapping[str, Any]] | None = None,
    warnings: list[str] | None = None,
) -> list[EntryError]:
    """Validate one entry. Returns its errors.

    A problem with the repository or issue link goes to `warnings`, and never
    fails the entry.

    `published` holds the previous export's child links by id. Left out, it
    treats every entry as new, so the validators gate it.
    """
    log(f"\n=== Processing {path} ===")
    entry = load_entry(path)

    url = entry.get("url")
    if not url:
        return [
            EntryError(
                f"{path}: Missing 'url' field",
                Actor.SUBMITTER,
                "Give the URL of the root catalog.json file.",
            )
        ]
    fragment = fragment_error(url)
    if fragment:
        return [EntryError(f"{path}: {fragment}", Actor.SUBMITTER, "Correct the catalog URL.")]
    if not url.endswith("catalog.json"):
        return [
            EntryError(
                f"{path}: URL must end with 'catalog.json'",
                Actor.SUBMITTER,
                "Give the URL of the root catalog.json file.",
            )
        ]

    # Checked before the crawl: it costs one DNS lookup rather than a walk of
    # the whole catalog tree, and an entry the registry cannot write back to
    # is rejected whether or not the catalog itself turns out to be sound.
    try:
        submitter = validate_submitter_email(entry.get("submitter_email"), path.stem)
    except ValueError as e:
        return [
            EntryError(
                f"{path}: {e}",
                Actor.SUBMITTER,
                "Give an email address that can receive mail.",
            )
        ]
    log(f"  Submitter: {submitter}")

    catalog_state = state.get(path.stem, {})
    if catalog_state.get("status") == "removed":
        log("  Note: Re-submitting previously removed catalog")
        log(f"  (Was removed due to: {catalog_state.get('failure_reason', 'unknown')})")

    others = sorted(existing_urls.get(normalize_url(url), set()) - {path.name})
    if others:
        return [
            EntryError(
                f"{path}: Duplicate catalog URL detected. "
                f"This catalog already exists in {', '.join(repr(o) for o in others)}",
                Actor.SUBMITTER,
                "If this is the same catalog, stop here. It needs no second entry. "
                "If it is another catalog, correct the catalog URL.",
            )
        ]

    gated = is_new_entry(path.stem, url, published or {}, deprecated=deprecation(entry).deprecated)

    # Fetch failures do not block edits to an existing catalog at its
    # registered URL, so an offline catalog can still be deprecated.
    try:
        result, report = crawl_and_validate(url, source_factory)
    except requests.exceptions.RequestException as e:
        if not gated:
            log(
                f"  Could not fetch the catalog ({e}). Its registered URL has not changed, so this does not block the pull request."
            )
            return []
        return [
            EntryError(
                f"{path}: Failed to fetch catalog: {e}",
                Actor.EITHER,
                "The URL can be wrong, or the host can have a fault or an outage. "
                "Open the URL without signing in. If it does not return the catalog, "
                "correct the URL or the host.",
            )
        ]
    except NotJson as e:
        # The crawl catches a child that fails, so this is the root.
        if not gated:
            log(
                f"  Could not read the catalog ({e}). Its registered URL has not changed, so this does not block the pull request."
            )
            return []
        if "html" not in e.content_type:
            return [
                EntryError(f"{path}: {e}.", Actor.PUBLISHER, "Make the hosted file valid JSON.")
            ]
        return [
            EntryError(
                f"{path}: {e}.",
                Actor.SUBMITTER,
                "Give the URL of the catalog.json file itself, not a page that shows it.",
            )
        ]
    except Exception as e:
        if not gated:
            log(
                f"  Could not process the catalog ({e}). Its registered URL has not changed, so this does not block the pull request."
            )
            return []
        return [
            EntryError(
                f"{path}: Error processing catalog: {e}",
                Actor.EITHER,
                "The cause is not known. Check that the URL returns a valid STAC catalog.",
            )
        ]

    log(f"  Title: {result['title']}")
    log(f"  Collections: {result['collection_count']}")
    features = result["feature_count"]
    log(f"  Features: {'no table:row_count declared' if features is None else features}")
    items = result["item_count"]
    log(f"  Items: {'not countable' if items is None else items}")
    log(f"  Assets: {result['asset_count']}")
    size = result["total_size_bytes"]
    log(f"  Size: {'no file:size declared' if size is None else f'{size} bytes'}")
    if result["counts_partial"]:
        log("  Warning: counts are a floor; part of this catalog did not enumerate")
    log(f"  Temporal: {result['temporal_extent']}")
    log(f"  API Type: {result['api_type']}")
    log(f"  BBox: {result['bbox']}")
    log(f"  Licenses: {result['licenses']}")
    log(f"  Updated: {result['updated']}")
    log(f"  Portolan version: {result['spec_version'] or 'not declared'}")
    if result["spec_version_mixed"]:
        log("  Warning: this catalog declares more than one Portolan version")
    log(f"  Validation: {result['validation']}")
    for warning in check_links(result, entry, (published or {}).get(path.stem)):
        log(f"  Warning: {warning}")
        if warnings is not None:
            warnings.append(f"{path}: {warning}")

    if report.error:
        log(f"  Validators could not run: {report.error}")
    for group in report.groups:
        log("  " + group.render().replace("\n", "\n  "))
    if report.passed:
        log("  rashid and stac-node-validator found no errors")

    if not gated:
        if not report.passed:
            log(
                "  Note: this catalog is already registered, so these findings "
                "do not fail the check"
            )
        return []

    errors = []
    if report.error:
        errors.append(
            EntryError(
                f"{path}: The validators could not run: {report.error}",
                Actor.EITHER,
                "The validators gave no answer. If the error names a document or a limit, "
                "ask a maintainer in this pull request. Otherwise, try again.",
            )
        )
    for group in report.groups:
        actor = Actor.PUBLISHER
        fix = (
            "Fix this problem in the hosted catalog. If a schema was not found but "
            "its URL opens, the catalog needs no change for it."
        )
        if group.tool == FETCH_TOOL:
            actor = Actor.EITHER
            fix = (
                "A link can be wrong, or the host can have a fault or an outage. "
                "Open the listed URLs. If one does not return its document, "
                "correct the link or the host."
            )
        errors.append(EntryError(f"{path}: {group.render()}", actor, fix))
    return errors


def collect_errors(
    *,
    changed_file: Path,
    catalog_dir: Path,
    added_file: Path | None = None,
    maintainer_approved: bool = False,
    export_path: Path = EXPORT_PATH,
    base_ref: str | None = None,
    warnings: list[str] | None = None,
) -> list[EntryError]:
    """Validate every changed entry. Returns its errors, and never raises.

    `warnings` collects the problems that do not fail the check.

    A crash would leave the notifier with no report to read, and the submitter
    with a red check and no explanation. So an unexpected failure becomes an
    error like any other. The traceback still reaches the run log.

    If you pass `added_file`, a deleted or edited entry fails unless you set
    `maintainer_approved`. The `id_errors` function also checks each new ID.
    Without `added_file`, only deletions require approval. CI always passes it.

    `export_path` decides which entries are new. CI passes the export from
    the base branch. The pull request can change its own copy, and an entry
    it lists there would skip the validators.

    `base_ref` names the branch the pull request merges into. The ID history
    rules in `id_errors` read Git history there. CI passes it.
    """
    try:
        state = load_state(export_path)
        published = load_links(export_path)
        existing_urls = url_holders(catalog_dir)

        errors: list[EntryError] = []
        if maintainer_approved:
            log("A maintainer approved the head commit. Changes to current entries pass.")
        else:
            errors.extend(deleted_entries(changed_file))
            if added_file is not None:
                errors.extend(modified_entries(changed_file, added_file))
        if added_file is not None:
            errors.extend(
                id_errors(
                    changed_file,
                    added_file,
                    catalog_dir=catalog_dir,
                    holders=existing_urls,
                    base_ref=base_ref,
                    maintainer_approved=maintainer_approved,
                )
            )
        errors.extend(
            deprecation_errors(
                changed_file,
                added_file,
                catalog_dir=catalog_dir,
                base_ref=base_ref,
                state=state,
            )
        )
        for path in changed_entries(changed_file):
            errors.extend(
                check_entry(
                    path,
                    existing_urls=existing_urls,
                    state=state,
                    source_factory=HttpFetcher,
                    published=published,
                    warnings=warnings,
                )
            )
        return errors
    except Exception as e:
        log(traceback.format_exc())
        return [
            EntryError(
                f"The validation run failed before it could check the entry: {e}",
                Actor.EITHER,
                "The cause is not known. If an entry file is not valid YAML, correct it.",
            )
        ]


def write_report(
    path: Path,
    errors: Sequence[EntryError],
    warnings: Sequence[str] = (),
    *,
    web_form: bool = False,
) -> None:
    """Record the outcome where the notifier can find it.

    The notifier prints each error with its actor and next step, and adds no
    advice of its own. `warnings` never fail the check.
    """
    report = {
        "ok": not errors,
        "errors": [
            {
                "message": e.message,
                "actor": e.actor,
                "next_step": e.next_step(web_form=web_form),
            }
            for e in errors
        ],
        "warnings": list(warnings),
    }
    path.write_text(json.dumps(report, indent=2) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--changed-file",
        default="changed.txt",
        help="File listing changed paths, one per line.",
    )
    parser.add_argument(
        "--added-file",
        help="File listing the new paths, one per line. "
        "Any other changed entry then needs a maintainer approval.",
    )
    parser.add_argument(
        "--maintainer-approved",
        action="store_true",
        help="A maintainer approved the head commit. Deleted and edited entries pass.",
    )
    parser.add_argument(
        "--web-form",
        action="store_true",
        help="The pull request came from the registry page. The next steps then "
        "say to submit the form again, not to push.",
    )
    parser.add_argument("--catalog-dir", default=str(CATALOG_DIR))
    parser.add_argument(
        "--export",
        default=str(EXPORT_PATH),
        help="The published export that decides which entries are new. "
        "CI passes the copy from the base branch.",
    )
    parser.add_argument(
        "--base-ref",
        help="The Git ref of the branch the pull request merges into, such as "
        "origin/main. The registry ID history rules read it. CI passes it.",
    )
    parser.add_argument(
        "--report",
        help="Write the outcome to this path as JSON. See the module docstring.",
    )
    args = parser.parse_args(argv)

    warnings: list[str] = []
    errors = collect_errors(
        changed_file=Path(args.changed_file),
        catalog_dir=Path(args.catalog_dir),
        added_file=Path(args.added_file) if args.added_file else None,
        maintainer_approved=args.maintainer_approved,
        export_path=Path(args.export),
        base_ref=args.base_ref,
        warnings=warnings,
    )

    if args.report:
        write_report(Path(args.report), errors, warnings, web_form=args.web_form)

    if errors:
        log("\n=== ERRORS ===")
        for err in errors:
            nested = err.message.replace("\n", "\n  ")
            log(f"  - {nested}")
            log(f"    {err.actor}: {err.next_step(web_form=args.web_form)}")
        return 1

    log("\n=== All changed catalogs validated successfully ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
