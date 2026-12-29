"""Daily growth totals from the Git history of the export and the entries."""

from __future__ import annotations

import csv
import io
import json
import os
import subprocess
from datetime import date, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from registry import growth
from registry.export import PREFIX


def git(*args, cwd, when=None):
    env = {**os.environ}
    if when:
        env |= {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=env)


def link(catalog_id, prefix=PREFIX, **fields):
    return {
        "rel": "child",
        "href": f"https://{catalog_id}.example/catalog.json",
        f"{prefix}id": catalog_id,
        **{f"{prefix}{k}": v for k, v in fields.items()},
    }


class Repo:
    """A registry repository whose commits land at chosen times."""

    def __init__(self, path):
        self.path = path
        git("init", "-q", "-b", "main", cwd=path)
        git("config", "user.email", "test@example.org", cwd=path)
        git("config", "user.name", "Test", cwd=path)
        git("config", "commit.gpgsign", "false", cwd=path)
        (path / "catalogs").mkdir()
        (path / "exports").mkdir()

    def export(self, links, when):
        doc = {"type": "Catalog", "links": [{"rel": "root", "href": "x"}, *links]}
        (self.path / "exports" / "catalogs.json").write_text(json.dumps(doc))
        self.commit(when, "exports/catalogs.json")

    def entry(self, name, email, when):
        (self.path / "catalogs" / f"{name}.yaml").write_text(
            f"url: https://{name}.example/catalog.json\nsubmitter_email: {email}\n"
        )
        self.commit(when, f"catalogs/{name}.yaml")

    def delete(self, name, when):
        git("rm", "-q", f"catalogs/{name}.yaml", cwd=self.path)
        git("commit", "-q", "-m", f"remove {name}", cwd=self.path, when=when)

    def commit(self, when, *paths):
        git("add", *paths, cwd=self.path)
        git("commit", "-q", "-m", f"change {when}", cwd=self.path, when=when)


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


class TestExportSnapshots:
    def test_keeps_the_last_export_of_each_day(self, repo):
        repo.export([link("a")], "2026-07-01T08:00:00+00:00")
        repo.export([link("a"), link("b")], "2026-07-01T20:00:00+00:00")
        repo.export([link("a")], "2026-07-03T09:00:00+00:00")
        snapshots = growth.export_snapshots(repo.path)
        assert {day: len(links) for day, links in snapshots.items()} == {
            date(2026, 7, 1): 2,
            date(2026, 7, 3): 1,
        }

    def test_dates_a_commit_by_its_utc_day(self, repo):
        repo.export([link("a")], "2026-07-01T23:30:00-05:00")
        assert list(growth.export_snapshots(repo.path)) == [date(2026, 7, 2)]

    def test_reads_the_legacy_prefix(self, repo):
        repo.export([link("a", prefix="portolan:", total_size_bytes=5)], "2026-07-01T08:00:00Z")
        (links,) = growth.export_snapshots(repo.path).values()
        assert links[0][PREFIX + "total_size_bytes"] == 5

    def test_a_repository_without_an_export_has_no_snapshots(self, repo):
        repo.entry("a", "x@example.org", "2026-07-01T08:00:00Z")
        assert growth.export_snapshots(repo.path) == {}


class TestEntryChanges:
    def test_records_adds_edits_and_deletions(self, repo):
        repo.entry("a", "One@Example.org ", "2026-07-01T08:00:00Z")
        repo.entry("a", "two@example.org", "2026-07-02T08:00:00Z")
        repo.delete("a", "2026-07-03T08:00:00Z")
        assert growth.entry_changes(repo.path) == {
            date(2026, 7, 1): [("a.yaml", "one@example.org")],
            date(2026, 7, 2): [("a.yaml", "two@example.org")],
            date(2026, 7, 3): [("a.yaml", None)],
        }

    def test_ignores_files_that_are_not_entries(self, repo):
        (repo.path / "catalogs" / "nested").mkdir()
        (repo.path / "catalogs" / "nested" / "b.yaml").write_text("submitter_email: b@x.org\n")
        (repo.path / "catalogs" / "README.md").write_text("notes\n")
        repo.commit("2026-07-01T08:00:00Z", "catalogs")
        assert growth.entry_changes(repo.path) == {}

    def test_an_entry_without_a_submitter_counts_as_empty(self, repo):
        (repo.path / "catalogs" / "a.yaml").write_text("url: https://a.example/\n")
        repo.commit("2026-07-01T08:00:00Z", "catalogs/a.yaml")
        assert growth.entry_changes(repo.path) == {date(2026, 7, 1): [("a.yaml", "")]}


def test_an_entry_with_invalid_yaml_counts_as_empty(repo):
    (repo.path / "catalogs" / "a.yaml").write_text("url: [unclosed\n")
    repo.commit("2026-07-01T08:00:00Z", "catalogs/a.yaml")
    assert growth.entry_changes(repo.path) == {date(2026, 7, 1): [("a.yaml", "")]}


class TestDailyCounts:
    def test_fills_each_day_and_keeps_the_last_export(self):
        snapshots = {date(2026, 7, 1): [link("a")], date(2026, 7, 4): [link("a"), link("b")]}
        rows = growth.daily_counts(snapshots, {})
        assert [(r.day.day, r.catalogs) for r in rows] == [(1, 1), (2, 1), (3, 1), (4, 2)]

    def test_counts_distinct_submitters_of_current_entries(self):
        changes = {
            date(2026, 7, 1): [("a.yaml", "x@e.org"), ("b.yaml", "x@e.org")],
            date(2026, 7, 2): [("c.yaml", "y@e.org"), ("d.yaml", "")],
            date(2026, 7, 3): [("c.yaml", None)],
        }
        rows = growth.daily_counts({}, changes)
        assert [r.submitters for r in rows] == [1, 2, 1]
        assert all(r.catalogs == 0 for r in rows)

    def test_an_entry_without_a_submitter_takes_its_later_one(self):
        changes = {
            date(2026, 7, 1): [("a.yaml", ""), ("placeholder.yaml", "")],
            date(2026, 7, 3): [("a.yaml", "x@e.org")],
            date(2026, 7, 4): [("a.yaml", "y@e.org")],
        }
        rows = growth.daily_counts({}, changes)
        assert [r.submitters for r in rows] == [1, 1, 1, 1]

    def test_a_total_is_missing_until_an_export_records_it(self):
        snapshots = {
            date(2026, 7, 1): [link("a")],
            date(2026, 7, 2): [link("a", total_size_bytes=10, feature_count=3), link("b")],
        }
        first, second = growth.daily_counts(snapshots, {})
        assert (first.total_size_bytes, first.feature_count) == (None, None)
        assert (second.total_size_bytes, second.feature_count) == (10, 3)

    def test_an_old_export_takes_the_newest_producers(self):
        producers = [{"name": "Agency  One"}, {"name": "agency one"}, {"name": "Two"}]
        snapshots = {
            date(2026, 7, 1): [link("a", producers=[]), link("gone")],
            date(2026, 7, 2): [link("a", producers=producers)],
        }
        first, second = growth.daily_counts(snapshots, {})
        assert first.producers == 2
        assert second.producers == 2

    def test_no_history_gives_no_rows(self):
        assert growth.daily_counts({}, {}) == []

    @given(
        st.dictionaries(
            st.dates(min_value=date(2026, 1, 1), max_value=date(2026, 3, 1)),
            st.lists(st.sampled_from("abcdef"), unique=True),
            max_size=6,
        ),
        st.dictionaries(
            st.dates(min_value=date(2026, 1, 1), max_value=date(2026, 3, 1)),
            st.lists(
                st.tuples(
                    st.sampled_from(["a.yaml", "b.yaml", "c.yaml"]),
                    st.sampled_from([None, "", "x", "y"]),
                )
            ),
            max_size=6,
        ),
    )
    def test_one_row_per_day_with_the_export_in_force(self, ids_by_day, changes):
        snapshots = {day: [link(i) for i in ids] for day, ids in ids_by_day.items()}
        rows = growth.daily_counts(snapshots, changes)
        days = sorted({*snapshots, *changes})
        if not days:
            assert rows == []
            return
        assert [r.day for r in rows] == [
            days[0] + timedelta(days=n) for n in range((days[-1] - days[0]).days + 1)
        ]
        for row in rows:
            in_force = [d for d in snapshots if d <= row.day]
            expected = len(snapshots[max(in_force)]) if in_force else 0
            assert row.catalogs == expected
            assert 0 <= row.submitters <= 3


class TestHistory:
    def test_reads_the_repository(self, repo):
        repo.entry("a", "x@example.org", "2026-07-01T08:00:00Z")
        repo.export([link("a", total_size_bytes=7)], "2026-07-02T08:00:00Z")
        rows = growth.history(repo.path)
        assert [(r.day, r.catalogs, r.submitters, r.total_size_bytes) for r in rows] == [
            (date(2026, 7, 1), 0, 1, None),
            (date(2026, 7, 2), 1, 1, 7),
        ]

    def test_follows_the_main_line_through_a_merge(self, repo):
        repo.export([link("a")], "2026-07-01T08:00:00Z")
        git("checkout", "-q", "-b", "side", cwd=repo.path)
        repo.entry("b", "y@example.org", "2026-07-02T08:00:00Z")
        git("checkout", "-q", "main", cwd=repo.path)
        git(
            "merge",
            "-q",
            "--no-ff",
            "-m",
            "merge",
            "side",
            cwd=repo.path,
            when="2026-07-05T08:00:00Z",
        )
        assert growth.entry_changes(repo.path) == {date(2026, 7, 5): [("b.yaml", "y@example.org")]}

    def test_outside_git_there_is_no_history(self, tmp_path):
        assert growth.history(tmp_path / "missing") == []

    def test_refuses_a_shallow_clone(self, repo, tmp_path):
        repo.export([link("a")], "2026-07-01T08:00:00Z")
        repo.export([link("b")], "2026-07-02T08:00:00Z")
        shallow = tmp_path / "shallow"
        git("clone", "-q", "--depth", "1", f"file://{repo.path}", str(shallow), cwd=tmp_path)
        with pytest.raises(growth.GrowthError, match="shallow clone"):
            growth.history(shallow)

    def test_a_shallow_fetch_of_another_branch_leaves_the_history_whole(self, repo, tmp_path):
        """The site workflows fetch the catalog index branch with --depth 1."""
        repo.export([link("a")], "2026-07-01T08:00:00Z")
        git("checkout", "-q", "--orphan", "index", cwd=repo.path)
        git("rm", "-rq", "--cached", ".", cwd=repo.path)
        (repo.path / "index.txt").write_text("index\n")
        repo.commit("2026-07-02T08:00:00Z", "index.txt")
        git("checkout", "-q", "-f", "main", cwd=repo.path)
        full = tmp_path / "full"
        git("clone", "-q", "--single-branch", f"file://{repo.path}", str(full), cwd=tmp_path)
        git("fetch", "-q", "--depth", "1", "origin", "index", cwd=full)
        assert (full / ".git" / "shallow").is_file()
        assert [r.catalogs for r in growth.history(full)] == [1]

    def test_an_unreadable_export_stops_the_count(self, repo, monkeypatch):
        repo.export([link("a")], "2026-07-01T08:00:00Z")
        real = growth._git
        monkeypatch.setattr(
            growth, "_git", lambda cwd, *args: None if args[0] == "show" else real(cwd, *args)
        )
        with pytest.raises(growth.GrowthError, match="cannot read"):
            growth.export_snapshots(repo.path)


def test_csv_leaves_a_missing_total_empty():
    rows = [
        growth.Day(date(2026, 7, 1), 1, 2, 3, None, None),
        growth.Day(date(2026, 7, 2), 1, 2, 3, 4, 5),
    ]
    table = list(csv.reader(io.StringIO(growth.to_csv(rows))))
    assert table == [
        ["day", "catalogs", "submitters", "producers", "total_size_bytes", "feature_count"],
        ["2026-07-01", "1", "2", "3", "", ""],
        ["2026-07-02", "1", "2", "3", "4", "5"],
    ]
