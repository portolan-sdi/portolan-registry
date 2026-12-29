"""When `Catalog feedback posted` passes, and when it waits.

`FakeGitHub` holds one pull request, so most tests assert on the status that
the script sets. The HTTP layer has its own tests at the end.
"""

from __future__ import annotations

import json

import check_catalog_feedback as feedback
import pytest
import responses
from check_catalog_feedback import GRADER_ID, GitHub, Grade, catalog_url, parse_grades

OLD, HEAD, NEWER = "a" * 40, "b" * 40, "c" * 40
PARCELS, ROADS = "catalogs/parcels.yaml", "catalogs/roads.yaml"
URL = "https://example.org/parcels/catalog.json"


def entry(url=URL, email="you@example.org"):
    return f"url: {url}\nsubmitter_email: {email}\n"


def metadata(head, path, letter):
    return f"<!-- graded-head: {head}; entry: {path}; grade: {letter}; entry-fingerprint: {'0' * 64} -->"


def grade(
    *graded,
    letter="B",
    user=GRADER_ID,
    marker="<!-- portolan-catalog-grader -->",
    updated="2026-12-22T10:00:00Z",
):
    """A comment in the form that the grader posts."""
    lines = [f"**Parcels — {letter}, with partial verification.**", "", marker]
    lines += [metadata(head, path, letter) for head, path in graded]
    return {"user": {"id": user}, "body": "\n".join(lines) + "\n", "updated_at": updated}


def added(*paths):
    return [{"filename": path, "status": "added"} for path in paths]


class FakeGitHub:
    def __init__(self, files, comments=(), contents=None, heads=(HEAD,), state="open"):
        self._files, self._comments = files, list(comments)
        self._contents = contents or {}
        self._heads = list(heads)
        self.state = state
        self.changed_files = len(files)
        self.statuses = []

    def pull(self, number):
        # The last head repeats, so a test names a second one to move the PR.
        sha = self._heads.pop(0) if len(self._heads) > 1 else self._heads[0]
        return {
            "number": number,
            "state": self.state,
            "changed_files": self.changed_files,
            "head": {"sha": sha},
        }

    def files(self, number):
        return self._files

    def comments(self, number):
        return self._comments

    def file_at(self, path, commit):
        return self._contents.get((path, commit))

    def set_status(self, commit, state, description, target_url):
        assert len(description) <= 140  # GitHub rejects a longer one.
        self.statuses.append((commit, state, target_url))


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("PR_NUMBER", "7")
    monkeypatch.setenv("RUN_URL", "https://example.org/run")
    monkeypatch.setattr(feedback, "LIST_WAIT_SECONDS", 0)

    def _run(github, argv=()):
        monkeypatch.setattr(feedback, "GitHub", lambda repository, token: github)
        assert feedback.main(list(argv)) == 0
        return github.statuses

    return _run


SUCCESS = [(HEAD, "success", "https://example.org/run")]
FAILURE = [(HEAD, "failure", "https://example.org/run")]
PENDING = [(HEAD, "pending", "https://example.org/run")]


@pytest.mark.parametrize(
    "files",
    [
        [],
        added("scripts/new.py", "exports/catalogs.json"),
        added("catalogs/nested/parcels.yaml", "catalogs/README.md"),
        [{"filename": PARCELS, "status": "modified"}],
        [{"filename": PARCELS, "status": "removed"}],
    ],
)
def test_a_pull_request_that_adds_no_catalog_passes_at_once(run, files):
    assert run(FakeGitHub(files)) == SUCCESS


def test_a_new_catalog_waits_for_the_grader(run):
    assert run(FakeGitHub(added(PARCELS))) == PENDING


@pytest.mark.parametrize("status", ["renamed", "copied"])
def test_an_entry_that_github_pairs_with_another_file_is_new(run, status):
    files = [{"filename": PARCELS, "previous_filename": ROADS, "status": status}]
    assert run(FakeGitHub(files)) == PENDING
    assert run(FakeGitHub(files, [grade((HEAD, PARCELS))])) == SUCCESS


@pytest.mark.parametrize("letter", ["A+", "A", "A-", "B+", "B"])
def test_a_b_or_better_passes(run, letter):
    comment = grade((HEAD, PARCELS), letter=letter)
    assert run(FakeGitHub(added(PARCELS), [comment])) == SUCCESS


@pytest.mark.parametrize("letter", ["B-", "C+", "C", "D", "F"])
def test_a_grade_below_b_fails(run, letter):
    comment = grade((HEAD, PARCELS), letter=letter)
    assert run(FakeGitHub(added(PARCELS), [comment])) == FAILURE


@pytest.mark.parametrize("letter", ["", "E", "b", "B?", "BB", "F+"])
def test_an_unreadable_letter_is_not_a_grade(run, letter):
    comment = grade((HEAD, PARCELS), letter=letter)
    assert run(FakeGitHub(added(PARCELS), [comment])) == PENDING


@pytest.mark.parametrize(("older", "newer", "expected"), [("D", "B", SUCCESS), ("A", "C", FAILURE)])
@pytest.mark.parametrize("reverse", [False, True])
def test_the_newest_grade_decides(run, older, newer, expected, reverse):
    comments = [
        grade((HEAD, PARCELS), letter=older, updated="2026-12-22T10:00:00Z"),
        grade((HEAD, PARCELS), letter=newer, updated="2026-12-22T11:00:00Z"),
    ]
    if reverse:  # An edited comment keeps its early place in the list.
        comments.reverse()
    assert run(FakeGitHub(added(PARCELS), comments)) == expected


@pytest.mark.parametrize(
    "newer",
    [
        pytest.param(grade((HEAD, PARCELS), letter="D"), id="covers-some-entries"),
        pytest.param(grade((HEAD, PARCELS), (HEAD, ROADS), letter="?"), id="unreadable"),
    ],
)
def test_an_older_pass_does_not_stand_in_for_a_newer_comment(run, newer):
    older = grade((HEAD, PARCELS), (HEAD, ROADS), letter="A", updated="2026-12-22T09:00:00Z")
    assert run(FakeGitHub(added(PARCELS, ROADS), [older, newer])) == PENDING


def test_a_waiting_status_says_what_is_missing():
    def description(*comments):
        github = FakeGitHub(added(PARCELS, ROADS), comments)
        state, text = feedback.evaluate(github, github.pull(7), github.files(7))
        assert state == "pending"
        return text

    assert "Waiting for a grade" in description()
    assert "no readable grade" in description(grade((HEAD, PARCELS), letter="?"))
    assert "does not cover" in description(grade((HEAD, PARCELS)))


def test_a_later_comment_from_anyone_else_changes_nothing(run):
    comments = [
        grade((HEAD, PARCELS)),
        grade((HEAD, PARCELS), letter="F", user=1, updated="2026-12-22T11:00:00Z"),
        {"user": {"id": GRADER_ID}, "body": "Thanks!", "updated_at": "2026-12-22T12:00:00Z"},
    ]
    assert run(FakeGitHub(added(PARCELS), comments)) == SUCCESS


def test_one_low_grade_fails_the_pull_request(run):
    comment = grade((HEAD, PARCELS), letter="A")
    comment["body"] += metadata(HEAD, ROADS, "C") + "\n"
    assert run(FakeGitHub(added(PARCELS, ROADS), [comment])) == FAILURE


def test_a_comment_that_contradicts_itself_fails(run):
    comment = grade((HEAD, PARCELS), letter="A")
    comment["body"] += metadata(HEAD, PARCELS, "D") + "\n"
    assert run(FakeGitHub(added(PARCELS), [comment])) == FAILURE


def test_a_matching_comment_from_another_author_does_not_count(run):
    comment = grade((HEAD, PARCELS), user=1)
    assert run(FakeGitHub(added(PARCELS), [comment])) == PENDING


def test_a_deleted_author_does_not_count():
    assert parse_grades({"user": None, "body": grade((HEAD, PARCELS))["body"]}) == set()


@pytest.mark.parametrize("marker", ["", "> <!-- portolan-catalog-grader -->"])
def test_a_comment_without_the_marker_on_its_own_line_does_not_count(run, marker):
    comment = grade((HEAD, PARCELS), marker=marker)
    assert run(FakeGitHub(added(PARCELS), [comment])) == PENDING


def test_a_grade_for_some_new_catalogs_leaves_the_status_waiting(run):
    comments = [grade((HEAD, PARCELS))]
    assert run(FakeGitHub(added(PARCELS, ROADS), comments)) == PENDING


def test_one_comment_can_cover_each_new_catalog(run):
    comments = [grade((HEAD, PARCELS), (HEAD, ROADS))]
    assert run(FakeGitHub(added(PARCELS, ROADS), comments)) == SUCCESS


def test_two_partial_comments_do_not_add_up(run):
    comments = [grade((HEAD, PARCELS)), grade((HEAD, ROADS))]
    assert run(FakeGitHub(added(PARCELS, ROADS), comments)) == PENDING


def test_an_older_grade_counts_while_the_url_is_the_same(run):
    contents = {
        (PARCELS, OLD): entry(email="old@example.org"),
        (PARCELS, HEAD): entry(email="new@example.org"),
    }
    github = FakeGitHub(added(PARCELS), [grade((OLD, PARCELS))], contents)
    assert run(github) == SUCCESS


@pytest.mark.parametrize(
    "before",
    [
        pytest.param(entry("https://example.org/other/catalog.json"), id="another-url"),
        pytest.param(None, id="no-file-at-the-graded-commit"),
        pytest.param("url: [", id="unreadable"),
    ],
)
def test_an_older_grade_of_another_catalog_does_not_count(run, before):
    contents = {(PARCELS, OLD): before, (PARCELS, HEAD): entry()}
    github = FakeGitHub(added(PARCELS), [grade((OLD, PARCELS))], contents)
    assert run(github) == PENDING


def test_an_entry_renamed_after_the_grade_does_not_count(run):
    contents = {(ROADS, OLD): entry(), (PARCELS, HEAD): entry()}
    github = FakeGitHub(added(PARCELS), [grade((OLD, ROADS))], contents)
    assert run(github) == PENDING


def test_a_push_during_the_run_leaves_the_status_to_the_newer_run(run):
    github = FakeGitHub(added(PARCELS), [grade((HEAD, PARCELS))], heads=(HEAD, NEWER))
    assert run(github) == []


def test_a_closed_pull_request_gets_no_status(run):
    assert run(FakeGitHub(added(PARCELS), state="closed")) == []


def test_a_dry_run_sets_no_status(run):
    assert run(FakeGitHub([]), ["--dry-run"]) == []


def test_an_incomplete_file_list_fails_the_run(run):
    github = FakeGitHub(added("scripts/new.py"))
    github.changed_files = 3001
    with pytest.raises(RuntimeError, match="1 of 3001 files"):
        run(github)
    assert github.statuses == []


def test_a_file_list_that_catches_up_is_read_again(run):
    github = FakeGitHub(added(PARCELS))
    lists = [[], added(PARCELS)]
    github.files = lambda number: lists.pop(0)
    assert run(github) == PENDING


def test_reads_the_metadata_of_a_comment():
    # The form of this comment, with the `grade` field added:
    # https://github.com/portolan-sdi/portolan-registry/pull/429#issuecomment-7854284026
    body = (
        "outside the verified results.\n\n<!-- portolan-catalog-grader -->\n"
        "<!-- graded-head: b5a83d3e7041f13c9e11738a30a631c085533d42; "
        "entry: catalogs/mec-colombia-100k-2024.yaml; grade: B; entry-fingerprint: "
        "d629ffbca0a0574f8b173bc7c1de9d1b1c6e26a09e95a60981334d0cfe2e428e -->\n"
    )
    expected = {
        Grade(
            "b5a83d3e7041f13c9e11738a30a631c085533d42",
            "catalogs/mec-colombia-100k-2024.yaml",
            "B",
        )
    }
    assert parse_grades({"user": {"id": GRADER_ID}, "body": body}) == expected
    crlf = body.replace("\n", "\r\n")
    assert parse_grades({"user": {"id": GRADER_ID}, "body": crlf}) == expected


@pytest.mark.parametrize("stale", ["pull", "files"])
def test_a_push_between_the_two_reads_is_read_again(run, stale):
    github = FakeGitHub(added(PARCELS, "README.md"), [grade((NEWER, PARCELS))])
    pull = {"number": 7, "state": "open", "changed_files": 2, "head": {"sha": NEWER}}
    pulls = [pull | {"changed_files": 1, "head": {"sha": HEAD}}] if stale == "pull" else []
    lists = [added("README.md")] if stale == "files" else []
    github.pull = lambda number: pulls.pop(0) if pulls else pull
    github.files = lambda number: lists.pop(0) if lists else added(PARCELS, "README.md")
    assert run(github) == [(NEWER, "success", "https://example.org/run")]


@pytest.mark.parametrize("text", [None, "", "- a", "url: 3", "url: ''", "url: [", "2026-13-45"])
def test_an_entry_without_a_url_has_none(text):
    assert catalog_url(text) is None


API = "https://api.github.com/repos/o/r"


@responses.activate
def test_the_client_reads_every_page():
    responses.get(
        f"{API}/issues/7/comments",
        json=[{"id": 1}],
        headers={"Link": f'<{API}/issues/7/comments?page=2>; rel="next"'},
        match=[responses.matchers.query_param_matcher({"per_page": "100"})],
    )
    responses.get(
        f"{API}/issues/7/comments",
        json=[{"id": 2}],
        match=[responses.matchers.query_param_matcher({"page": "2"})],
    )
    assert [c["id"] for c in GitHub("o/r", "t").comments(7)] == [1, 2]


@responses.activate
def test_the_client_reads_a_file_at_a_commit():
    query = [responses.matchers.query_param_matcher({"ref": OLD})]
    responses.get(f"{API}/contents/{PARCELS}", body=entry(), match=query)
    responses.get(f"{API}/contents/{ROADS}", status=404, match=query)
    github = GitHub("o/r", "t")
    assert catalog_url(github.file_at(PARCELS, OLD)) == URL
    assert github.file_at(ROADS, OLD) is None


@responses.activate
def test_the_whole_run_sets_the_status_on_the_head(monkeypatch):
    for name, value in {
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_TOKEN": "t",
        "PR_NUMBER": "7",
        "RUN_URL": "https://example.org/run",
    }.items():
        monkeypatch.setenv(name, value)
    pull = {"number": 7, "state": "open", "changed_files": 1, "head": {"sha": HEAD}}
    responses.get(f"{API}/pulls/7", json=pull)
    responses.get(f"{API}/pulls/7/files", json=added(PARCELS))
    responses.get(f"{API}/issues/7/comments", json=[grade((HEAD, PARCELS), letter="B")])
    sent = responses.post(f"{API}/statuses/{HEAD}", json={}, status=201)
    assert feedback.main([]) == 0
    assert json.loads(sent.calls[0].request.body) == {
        "context": "Catalog feedback posted",
        "state": "success",
        "description": "Each new catalog has a B or better.",
        "target_url": "https://example.org/run",
    }
