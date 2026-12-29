"""Check that a catalog's repository and issue links lead to its real source.

A repository passes when anyone can clone it and it holds the metadata of the
catalog that links it. The check reads the repository with git and without
credentials, so it works on any git host and uses no API quota. The clone has
one commit and no file contents. git then fetches the few files the check
reads, and it never checks out a working tree.

A problem is a warning. It never fails a submission and never changes the
status of a catalog.
"""

from __future__ import annotations

import json
import os
import re

# bandit B404: this module runs git without a shell.
import subprocess  # nosec B404
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from registry.crawl import CrawlResult
from registry.fetch import HttpFetcher
from registry.links import is_web_url, split_repository
from registry.report import log
from registry.validators import code_span

# The values of `status` on the published `vcs` and `issues` objects.
VERIFIED = "verified"
UNREACHABLE = "unreachable"
TEMPLATE = "template"
UNMATCHED = "unmatched"
REACHABLE = "reachable"

# portolan-catalog-template ships these values, and its setup replaces them.
TEMPLATE_ID = "example-catalog"
TEMPLATE_CONFIG = "catalog.publish.yaml"
TEMPLATE_TODO = "TODO(setup)"
# TEMPLATE_TODO is not in this list. The template also writes it in a comment
# of the settings file, and that comment can stay after the setup.
TEMPLATE_SENTINELS = ("EXAMPLE-BUCKET", "EXAMPLE-PREFIX", "example.invalid")

# The characters that git permits in a branch or tag name, less a leading
# hyphen. schema/entry.schema.json holds the same pattern.
REF_RE = re.compile(r"[^-\s~^:?*\[\\][^\s~^:?*\[\\]*")

# git asks for a name when the host answers 401. GitHub sends the same answer
# for a private repository and for one that does not exist.
NOT_PUBLIC = re.compile(
    r"could not read Username|Authentication failed|"
    r"repository '.*' not found|returned error: (?:401|404|410)",
    re.IGNORECASE,
)
NO_SUCH_REF = re.compile(r"Remote branch .* not found")

# The limit for all git commands of one check. A slow host can otherwise hold
# the nightly for the limit of each command, once per file.
CHECK_SECONDS = 90
GIT_PROTOCOLS = "https:http"

# Each catalog.json that the check reads costs one request. The check reads
# the outermost files first, and the root of a catalog is one of them.
MAX_CATALOGS_READ = 40


@dataclass(frozen=True)
class Answer:
    """What a check found. `status` is None when the check got no answer."""

    status: str | None
    detail: str = ""


class GitError(Exception):
    """git failed, or did not finish. The message is what it wrote."""


def _git(home: str, *args: str, timeout: float) -> bytes:
    """Run git with none of this machine's configuration or credentials.

    A maintainer's machine can hold a credential helper, a `.netrc`, or a
    token. With any of them, a private repository would look public.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "SSH_"))}
    env |= {
        "HOME": home,
        "USERPROFILE": home,
        "XDG_CONFIG_HOME": home,
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": GIT_PROTOCOLS,
    }
    try:
        # bandit B603, B607: no shell, and git comes from PATH by design.
        proc = subprocess.run(  # nosec B603 B607
            ["git", *args], capture_output=True, env=env, timeout=timeout
        )
    except subprocess.TimeoutExpired as e:
        raise GitTimeout(str(e)) from e
    # ValueError is an argument with a null byte, which a catalog can declare.
    except (OSError, ValueError) as e:
        raise GitError(str(e)) from e
    if proc.returncode != 0:
        raise GitError(proc.stderr.decode(errors="replace").strip())
    return proc.stdout


class GitTimeout(GitError):
    """The check ran out of time, which says nothing about the repository."""


class Clone:
    """The files at the head of one repository, read on demand."""

    def __init__(self, url: str, ref: str | None, root: Path) -> None:
        self._home = str(root)
        self._dir = str(root / "repo")
        self._deadline = time.monotonic() + CHECK_SECONDS
        branch = [f"--branch={ref}"] if ref else []
        self._git(
            *("clone", "--quiet", "--depth=1", "--filter=blob:none", "--no-checkout"),
            *branch,
            *("--", url, self._dir),
        )
        self.files = self._list()

    def _git(self, *args: str) -> bytes:
        return _git(self._home, *args, timeout=max(0.0, self._deadline - time.monotonic()))

    def _list(self) -> frozenset[str]:
        # An empty repository clones, and has no HEAD commit to list.
        try:
            self._git("-C", self._dir, "rev-parse", "--quiet", "--verify", "HEAD")
        except GitTimeout:
            raise
        except GitError:
            return frozenset()
        out = self._git("-C", self._dir, "ls-tree", "-r", "-z", "--name-only", "HEAD")
        return frozenset(name for name in out.decode(errors="replace").split("\0") if name)

    def read(self, path: str) -> bytes:
        return self._git("-C", self._dir, "cat-file", "blob", f"HEAD:{path}")

    def catalog(self, path: str) -> dict[str, Any] | None:
        """The JSON object at `path`, or None when the file holds anything else."""
        try:
            doc = json.loads(self.read(path))
        except (ValueError, RecursionError):
            return None
        return doc if isinstance(doc, dict) else None


def _same_repository(a: str, b: str) -> bool:
    def key(href: str) -> str:
        repo = split_repository(href)[0].split("://", 1)[1]
        return repo.removesuffix(".git").lower()

    return key(a) == key(b)


def _links_back(doc: Mapping[str, Any], repo: str) -> bool:
    links = doc.get("links")
    return any(
        isinstance(link, Mapping)
        and link.get("rel") == "vcs"
        and is_web_url(link.get("href"))
        and _same_repository(link["href"], repo)
        for link in (links if isinstance(links, list) else [])
    )


def _has_template_config(clone: Clone, catalog_path: str) -> bool:
    """True when the publish settings nearest `catalog_path` are the template's."""
    for folder in PurePosixPath(catalog_path).parents:
        config = str(folder / TEMPLATE_CONFIG)
        if config in clone.files:
            text = clone.read(config).decode(errors="replace")
            return any(sentinel in text for sentinel in TEMPLATE_SENTINELS)
    return False


def _candidates(files: frozenset[str], folder: str | None) -> list[str]:
    """The catalog.json files that can be the root, the outermost first."""
    if folder is not None:
        path = str(PurePosixPath(folder) / "catalog.json")
        return [path] if path in files else []
    found = (f for f in files if PurePosixPath(f).name == "catalog.json")
    return sorted(found, key=lambda f: (f.count("/"), f))


def inspect(clone: Clone, repo: str, catalog_id: str | None, folder: str | None) -> Answer:
    """Compare the catalogs in `clone` with the published catalog.

    The id decides. When the entry or the link names a folder, a `vcs` link
    back to this repository is also enough. Without a folder it is not: in a
    repository that holds several catalogs, a sibling links back too.
    """
    candidates = _candidates(clone.files, folder)
    outermost: tuple[str, Mapping[str, Any]] | None = None
    match: tuple[str, Mapping[str, Any]] | None = None
    for path in candidates[:MAX_CATALOGS_READ]:
        doc = clone.catalog(path)
        if doc is None:
            continue
        outermost = outermost or (path, doc)
        same_id = catalog_id is not None and doc.get("id") == catalog_id
        if same_id or (folder is not None and _links_back(doc, repo)):
            match = (path, doc)
            break

    nearest, found = match or outermost or ("catalog.json", {})
    if found.get("id") == TEMPLATE_ID or _has_template_config(clone, nearest):
        return Answer(TEMPLATE, "is an unedited copy of the Portolan catalog template")
    if match:
        return Answer(VERIFIED)
    if len(candidates) > MAX_CATALOGS_READ:
        return Answer(None, f"holds more than {MAX_CATALOGS_READ} catalog.json files")
    if folder is not None and not candidates:
        return Answer(UNMATCHED, f"has no catalog.json in the folder {code_span(folder)}")
    if not candidates:
        return Answer(UNMATCHED, "has no catalog.json")
    return Answer(UNMATCHED, f"has no catalog.json with the id {code_span(str(catalog_id))}")


def check_repository(
    href: str, catalog_id: str | None, *, ref: str | None = None, folder: str | None = None
) -> Answer:
    """Whether the public can read the repository, and whether it is the source."""
    if TEMPLATE_TODO in href:
        return Answer(TEMPLATE, "is the placeholder of the Portolan catalog template")
    if ref is not None and not REF_RE.fullmatch(ref):
        return Answer(UNMATCHED, f"cannot have a branch or tag {code_span(ref)}")
    repo = split_repository(href)[0]
    with tempfile.TemporaryDirectory(prefix="portolan-source-", ignore_cleanup_errors=True) as tmp:
        try:
            return inspect(Clone(repo, ref, Path(tmp)), repo, catalog_id, folder)
        except GitError as e:
            message = str(e)
    if NO_SUCH_REF.search(message):
        return Answer(UNMATCHED, f"has no branch or tag {code_span(str(ref))}")
    if NOT_PUBLIC.search(message):
        return Answer(UNREACHABLE, "is private or does not exist")
    return Answer(None, f"gave no answer: {code_span(message[-300:])}")


def check_page(href: str) -> Answer:
    """Whether the issue tracker answers a reader who is not signed in."""
    if TEMPLATE_TODO in href:
        return Answer(UNREACHABLE, "is the placeholder of the Portolan catalog template")
    status = HttpFetcher().status(href)
    if status == 200:
        return Answer(REACHABLE)
    if status in (401, 404, 410):
        return Answer(UNREACHABLE, f"answers HTTP {status}, so it is private or does not exist")
    return Answer(None, f"gave no answer (HTTP {status})" if status else "gave no answer")


def _ask(check: Callable[[], Answer]) -> Answer:
    """The answer of `check`, or no answer when it raises.

    The URLs come from the publishers. One malformed URL must not end a run
    that covers every catalog.
    """
    try:
        return check()
    except Exception as e:
        return Answer(None, f"gave no answer: {code_span(repr(e)[-300:])}")


def _settle(link: dict[str, Any], answer: Answer, previous: object) -> None:
    """Set `status`, and keep the last one when this run got no answer.

    Without this, each night with a slow host would write a new export. An
    answer about another href, ref, or folder does not carry over.
    """
    link["status"] = answer.status
    if answer.status is None and isinstance(previous, Mapping):
        same = all(previous.get(k) == link.get(k) for k in ("href", "ref", "path"))
        link["status"] = previous.get("status") if same else None


def _folder(value: str) -> str:
    """`value` as `ls-tree` spells a folder. The repository root is `.`."""
    return str(PurePosixPath(value.strip("/") or "."))


def check_links(
    result: CrawlResult,
    entry: Mapping[str, Any],
    previous_link: Mapping[str, Any] | None = None,
) -> list[str]:
    """Check the links the crawl found, and record a status on each.

    The entry's `vcs_ref` and `vcs_path` replace what the link's URL names.
    Returns one Markdown warning for each problem.
    """
    previous_link = previous_link or {}
    warnings = []

    vcs = result.get("vcs")
    overrides = {
        "ref": entry.get("vcs_ref"),
        "path": entry.get("vcs_path"),
    }
    if vcs is not None:
        vcs.update({k: v for k, v in overrides.items() if isinstance(v, str) and v})
        if "path" in vcs:
            vcs["path"] = _folder(vcs["path"])
        href, ref, folder = vcs["href"], vcs.get("ref"), vcs.get("path")
        answer = _ask(
            lambda: check_repository(href, result.get("catalog_id"), ref=ref, folder=folder)
        )
        _settle(vcs, answer, previous_link.get("portolan_registry:vcs"))
        if answer.status != VERIFIED:
            warnings.append(f"The repository {code_span(vcs['href'])} {answer.detail}.")
    elif any(overrides.values()):
        warnings.append(
            "The entry sets `vcs_ref` or `vcs_path`, but the root catalog has no `vcs` link."
        )

    issues = result.get("issues")
    if issues is not None:
        page = issues["href"]
        answer = _ask(lambda: check_page(page))
        _settle(issues, answer, previous_link.get("portolan_registry:issues"))
        if answer.status != REACHABLE:
            warnings.append(f"The issue tracker {code_span(issues['href'])} {answer.detail}.")
    return warnings


def link_drift(result: CrawlResult, previous_link: Mapping[str, Any] | None) -> list[str]:
    """One line for each link that the publisher changed or dropped."""
    changes = []
    for name, link in (("vcs", result.get("vcs")), ("issues", result.get("issues"))):
        before = ((previous_link or {}).get(f"portolan_registry:{name}") or {}).get("href")
        after = (link or {}).get("href")
        if before and before != after:
            changes.append(f"The {name} link changed from {before} to {after or 'no link'}.")
    return changes


def check_and_log(
    result: CrawlResult, entry: Mapping[str, Any], previous_link: Mapping[str, Any] | None
) -> None:
    """`check_links` and `link_drift` for a run that publishes, as log lines."""
    for line in [*link_drift(result, previous_link), *check_links(result, entry, previous_link)]:
        log(f"  Warning: {line}")
