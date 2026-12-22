"""Which root links the registry publishes, and how it reads their URLs."""

from __future__ import annotations

import pytest

from registry.links import declared_issues, declared_vcs, split_repository


def root(*links):
    return {"links": [{"rel": rel, "href": href} for rel, href in links]}


def test_reads_both_links():
    catalog = root(
        ("vcs", "https://github.com/portolan-mirrors/unosat"),
        ("issues", "https://github.com/portolan-mirrors/unosat/issues"),
    )
    assert declared_vcs(catalog) == {
        "href": "https://github.com/portolan-mirrors/unosat",
        "status": None,
    }
    assert declared_issues(catalog) == {
        "href": "https://github.com/portolan-mirrors/unosat/issues",
        "status": None,
    }


@pytest.mark.parametrize("catalog", [{}, {"links": None}, {"links": ["x"]}, root(("self", "x"))])
def test_a_catalog_that_declares_neither(catalog):
    assert declared_vcs(catalog) is None
    assert declared_issues(catalog) is None


@pytest.mark.parametrize(
    "href",
    [
        "javascript:alert(1)",
        "git@github.com:o/r.git",
        "../repo",
        "https://user:token@github.com/o/r",
        "https://",
        "https://[bad",
        None,
        7,
    ],
)
def test_only_a_public_web_url_reaches_the_export(href):
    assert declared_vcs(root(("vcs", href))) is None


def test_the_first_usable_link_wins():
    catalog = root(("vcs", "git@github.com:o/r.git"), ("vcs", "https://github.com/o/r"))
    assert declared_vcs(catalog) == {"href": "https://github.com/o/r", "status": None}


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("https://github.com/o/r/", ("https://github.com/o/r", None, None)),
        ("https://github.com/o/r?tab=readme", ("https://github.com/o/r", None, None)),
        ("https://github.com/o/r/tree/main", ("https://github.com/o/r", "main", None)),
        ("https://github.com/o/r/tree/main/a/b/", ("https://github.com/o/r", "main", "a/b")),
        ("https://gitlab.com/g/s/r/-/tree/v1/a", ("https://gitlab.com/g/s/r", "v1", "a")),
        ("https://github.com/o/r/tree/a%2Fb/c%20d", ("https://github.com/o/r", "a/b", "c d")),
        ("https://github.com/o/tree", ("https://github.com/o/tree", None, None)),
    ],
)
def test_splits_a_folder_page(href, expected):
    assert split_repository(href) == expected


def test_a_folder_page_records_its_ref_and_folder():
    vcs = declared_vcs(root(("vcs", "https://github.com/o/r/tree/main/a")))
    assert vcs == {
        "href": "https://github.com/o/r/tree/main/a",
        "ref": "main",
        "path": "a",
        "status": None,
    }
