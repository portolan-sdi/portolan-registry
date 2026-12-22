"""A local copy of a catalog's metadata tree, for the validators to read.

rashid and stac-node-validator both validate a directory, not a URL. The
crawl already fetches every catalog and collection document, so
`MirroringFetcher` writes each one to disk as the crawl reads it.

The crawl alone does not make a tree the validators can judge. It counts item
links and never fetches the items, and it never reads AGENTS.md or README.md.
rashid resolves every structural link against the file tree and requires both
documents next to each catalog and collection. A mirror without them fails
every catalog that has items or documents. So `complete_mirror` fetches what
the crawl skipped: the targets of `child` and `item` links, and the two
documents beside each catalog and collection. It fetches metadata only. Asset
bytes stay out of the gate.

Each file goes to the path its URL has relative to the root catalog's
directory, so a relative href in a mirrored document resolves to the mirrored
target. A URL outside that directory has no place in the tree and is not
mirrored.
"""

from __future__ import annotations

import json
import posixpath
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Protocol, TypeVar
from urllib.parse import unquote, urlsplit

import requests

from registry.crawl import asset_sizes
from registry.fetch import Fetcher, NotFound, resolve_url
from registry.report import log

# The relations whose targets rashid resolves against the file tree and the
# crawl may not have fetched. root, parent, and collection point back up the
# tree at documents the crawl has already read.
FOLLOWED_RELS = ("child", "item")

# PORTO-CORE-061 and PORTO-CORE-062: every catalog and collection directory
# holds both. rashid checks that each file exists and reads the README.
SIDECARS = ("AGENTS.md", "README.md")

# Items outnumber collections by orders of magnitude, and each fetch waits
# on the host. epoch-forest-typology-2020 mirrors to 135,914 documents. In
# October 2026, 8 threads fetched 50,000 of them in 20 minutes. 64 threads
# fetched all of them in 11 minutes, with no failures.
WORKERS = 64

# The most documents one mirror fetches. The largest registered catalog,
# epoch-forest-typology-2020, linked 135,542 items in October 2026. A server
# that makes up a new child URL on each request would otherwise hold the job
# until it times out.
MAX_DOCUMENTS = 500_000

# How often the mirror logs its progress. A large catalog fetches for many
# minutes, and a log with no output reads as a job that hangs.
PROGRESS_EVERY = 10_000

T = TypeVar("T")


class MirrorFull(requests.RequestException):
    """The mirror reached its document limit, so the URL was not fetched."""


class MirrorSource(Fetcher, Protocol):
    """A Fetcher that can also return a document's raw bytes."""

    def get_bytes(self, url: str, timeout: float = 30) -> bytes:
        """Fetch a document. Raises NotFound for a missing file.

        HttpFetcher raises NotFound on 404, on 410, and on an S3 403
        AccessDenied. See `registry.fetch.NotFound`.
        """
        ...


def _is_container(doc: Any) -> bool:
    return isinstance(doc, dict) and doc.get("type") in ("Catalog", "Collection")


class Mirror:
    """Files written under `dest`, and what happened to each URL."""

    def __init__(self, root_url: str, dest: Path, *, max_documents: int = MAX_DOCUMENTS) -> None:
        self._root_url = root_url
        parts = urlsplit(root_url)
        self._origin = (parts.scheme, parts.netloc)
        self._base = posixpath.dirname(unquote(parts.path)).rstrip("/") + "/"
        self.dest = dest
        self.max_documents = max_documents
        # True when the mirror stopped at `max_documents`. The tree on disk
        # then has holes, so no validator verdict on it means anything.
        self.truncated = False
        # "<url>: <error>" for each document that fetched and could not be
        # written. Two hrefs can need the same path as a file and as a
        # directory, or a name can be too long for the file system. The
        # mirror then differs from the catalog, which is not the catalog's
        # fault and is not a finding about it.
        self.unwritable: list[str] = []
        # URL -> parsed document, for every catalog and collection mirrored.
        self.containers: dict[str, dict[str, Any]] = {}
        # The same for those outside the root catalog's directory. The mirror
        # does not follow their links, and document_counts counts them.
        self.outside_containers: dict[str, dict[str, Any]] = {}
        # URL -> asset sizes, for each document that the crawl did not read.
        # The items themselves would not fit in memory for a large catalog.
        self.asset_sizes: dict[str, dict[str, int | None]] = {}
        # Every URL whose document is on disk.
        self.written: set[str] = set()
        # Every URL a fetch was started for, whether or not it succeeded.
        self.attempted: set[str] = set()
        # "<url>: <error>" for each fetch that failed for a reason other than
        # the file not being there. A missing file is rashid's finding to
        # report. A server error is not a fact about the catalog.
        self.failures: list[str] = []
        # Linked URLs outside the root catalog's directory, left unmirrored.
        self.outside: list[str] = []

    def path_for(self, url: str) -> Path | None:
        """Where `url` lives in the mirror, or None if outside the tree.

        The path is percent-decoded, because rashid decodes an href before it
        looks for the file.
        """
        parts = urlsplit(url)
        if (parts.scheme, parts.netloc) != self._origin:
            return None
        # normpath folds every "..", so a path that still starts with the
        # base cannot climb out of `dest`. The decode comes first, so that
        # normpath also folds an encoded "..".
        path = posixpath.normpath(unquote(parts.path))
        # No file name can hold a NUL, and pathlib raises ValueError for one.
        if not path.startswith(self._base) or "\x00" in path:
            return None
        rel = path[len(self._base) :]
        if not rel or rel.startswith("/"):
            return None
        return self.dest / rel

    def write(self, url: str, data: bytes) -> bool:
        """Write `data` at the mirror path for `url`. False if outside.

        A write that fails goes to `unwritable` and does not raise.
        """
        path = self.path_for(url)
        if path is None:
            return False
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            self.written.add(url)
        except OSError as e:
            self.unwritable.append(f"{url}: {e}")
        return True

    def full(self) -> bool:
        """True when the mirror holds no room for another fetch."""
        if len(self.attempted) >= self.max_documents:
            self.truncated = True
        return self.truncated

    def problem(self) -> str | None:
        """Why the mirror cannot stand in for the catalog, or None."""
        if self.truncated:
            return (
                f"the catalog links more than {self.max_documents} documents, "
                "which is more than the registry mirrors"
            )
        if self.unwritable:
            return (
                f"{len(self.unwritable)} document(s) could not be written to the "
                f"mirror, first {self.unwritable[0]}"
            )
        return None

    def document_counts(self) -> tuple[int, int]:
        """How many documents the catalog links, and how many are in the mirror.

        Documents are catalogs, collections, and items, with the root
        included. A document with no `.json` suffix is not in the second
        number, because rashid does not look for one.
        """
        linked = {self._root_url}
        for url, doc in (*self.containers.items(), *self.outside_containers.items()):
            linked.update(_linked(url, doc))
        checked = [url for url in linked & self.written if urlsplit(url).path.endswith(".json")]
        return len(linked), len(checked)

    def complete(self) -> bool:
        """True when every document that the catalog links was read."""
        containers = self.containers | self.outside_containers
        return all(
            target in containers or target in self.asset_sizes
            for url, doc in containers.items()
            for target in _linked(url, doc)
        )

    def add_document(self, url: str, doc: Any) -> None:
        """Write a parsed document the crawl already holds."""
        if not self.write(url, json.dumps(doc, indent=2).encode("utf-8")):
            self.outside.append(url)
            if _is_container(doc):
                self.outside_containers[url] = doc
            return
        if _is_container(doc):
            self.containers[url] = doc


class MirroringFetcher:
    """Wraps a Fetcher and writes every JSON document it returns to a Mirror.

    The crawl decides what to fetch, so the mirror costs it no requests of
    its own.
    """

    def __init__(self, inner: Fetcher, mirror: Mirror) -> None:
        self._inner = inner
        self.mirror = mirror

    def get_json(self, url: str, timeout: float = 30) -> Any:
        if self.mirror.full():
            raise MirrorFull(f"{url}: not fetched, the mirror is full")
        self.mirror.attempted.add(url)
        doc = self._inner.get_json(url, timeout)
        self.mirror.add_document(url, doc)
        return doc

    def probe(self, url: str, timeout: float = 5) -> bool:
        return self._inner.probe(url, timeout)

    def head(self, url: str, timeout: float = 5) -> Mapping[str, str] | None:
        return self._inner.head(url, timeout)


def _linked(url: str, doc: dict[str, Any]) -> list[str]:
    """The URL of each document that this container links as a child or an item."""
    linked = []
    for link in doc.get("links") or []:
        if not isinstance(link, dict):
            continue
        href = link.get("href")
        if link.get("rel") in FOLLOWED_RELS and isinstance(href, str) and href:
            linked.append(resolve_url(url, href))
    return linked


def _wanted(url: str, doc: dict[str, Any]) -> list[str]:
    """Every URL this container needs in the mirror, fetched or not."""
    directory = url.rsplit("/", 1)[0]
    return [*(f"{directory}/{name}" for name in SIDECARS), *_linked(url, doc)]


def _with_progress(results: Iterable[T], total: int) -> Iterator[T]:
    """Yield `results` and log a line after each PROGRESS_EVERY of them."""
    if total > PROGRESS_EVERY:
        log(f"  Mirroring {total} documents")
    for done, result in enumerate(results, start=1):
        if done % PROGRESS_EVERY == 0:
            log(f"  Mirrored {done} of {total} documents")
        yield result


def complete_mirror(
    mirror: Mirror,
    source_factory: Callable[[], MirrorSource],
    *,
    workers: int = WORKERS,
) -> None:
    """Fetch what the validators need and the crawl did not read.

    Runs in waves. Each wave fetches the items, children, and documents of
    the containers found so far. A child the crawl never reached, such as a
    collection nested in a collection, joins the next wave.

    `source_factory` builds one source per worker thread, because HttpFetcher
    makes no thread-safety promise for a shared session.
    """
    local = threading.local()

    def fetch(url: str) -> tuple[str, bytes | Exception]:
        if not hasattr(local, "source"):
            local.source = source_factory()
        try:
            return url, local.source.get_bytes(url)
        except Exception as e:
            return url, e

    pending = dict(mirror.containers)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while pending:
            wave: list[str] = []
            for url, doc in pending.items():
                if mirror.truncated:
                    break
                for target in _wanted(url, doc):
                    if target in mirror.attempted:
                        continue
                    if mirror.full():
                        break
                    mirror.attempted.add(target)
                    if mirror.path_for(target) is None:
                        mirror.outside.append(target)
                        continue
                    wave.append(target)

            pending = {}
            for url, data in _with_progress(pool.map(fetch, wave), len(wave)):
                if isinstance(data, NotFound):
                    continue
                if isinstance(data, Exception):
                    mirror.failures.append(f"{url}: {data}")
                    log(f"  Warning: Failed to fetch {url}: {data}")
                    continue
                mirror.write(url, data)
                # Written as served. A document that does not parse stays in
                # the mirror, so rashid reports it as broken rather than as
                # missing.
                try:
                    doc = json.loads(data)
                except ValueError:
                    continue
                if isinstance(doc, dict):
                    mirror.asset_sizes[url] = asset_sizes(url, doc)
                if _is_container(doc):
                    mirror.containers[url] = doc
                    pending[url] = doc
