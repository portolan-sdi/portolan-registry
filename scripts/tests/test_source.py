"""The repository check, run with the real git on local repositories.

No test reaches the network. The clones use the `file` protocol, which the
check refuses outside these tests.
"""

from __future__ import annotations

import json
import subprocess

import pytest
import responses

from registry import source
from registry.source import (
    REACHABLE,
    TEMPLATE,
    UNMATCHED,
    UNREACHABLE,
    VERIFIED,
    Answer,
    check_links,
    check_page,
    check_repository,
    link_drift,
)

REPO = "https://github.com/o/r"
SENTINEL_CONFIG = "write_prefix: s3://EXAMPLE-BUCKET/EXAMPLE-PREFIX\n"


def catalog(catalog_id, vcs=None):
    links = [{"rel": "vcs", "href": vcs}] if vcs else []
    return json.dumps({"type": "Catalog", "id": catalog_id, "links": links})


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """Commit files to a repository, and serve it as REPO."""
    root = tmp_path / "origin"
    root.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.org")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    git("config", "uploadpack.allowFilter", "true")

    real = source.Clone
    monkeypatch.setattr(source, "GIT_PROTOCOLS", "file")
    monkeypatch.setattr(
        source, "Clone", lambda url, ref, home: real(root.resolve().as_uri(), ref, home)
    )

    def commit(files, branch=None):
        if branch:
            git("checkout", "-q", "-b", branch)
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git("add", "-A")
        git("commit", "-q", "-m", "files")
        if branch:
            git("checkout", "-q", "main")

    return commit


class TestRepository:
    def test_a_matching_id_passes(self, repo):
        repo({"catalog/catalog.json": catalog("parcels"), "catalog.publish.yaml": "region: x\n"})
        assert check_repository(REPO, "parcels") == Answer(VERIFIED)

    def test_finds_the_catalog_among_several(self, repo):
        repo({f"{c}/catalog/catalog.json": catalog(c) for c in ("a", "b", "c")})
        assert check_repository(REPO, "c").status == VERIFIED

    def test_an_unedited_template_is_flagged(self, repo):
        """gwl-fcs30d linked such a repository in December 2026."""
        repo(
            {
                "catalog/catalog.json": catalog("example-catalog"),
                "catalog.publish.yaml": SENTINEL_CONFIG,
            }
        )
        assert check_repository(REPO, "gwl-fcs30d").status == TEMPLATE

    def test_template_settings_flag_a_renamed_catalog(self, repo):
        repo({"catalog/catalog.json": catalog("a"), "catalog.publish.yaml": SENTINEL_CONFIG})
        assert check_repository(REPO, "a").status == TEMPLATE

    def test_a_leftover_setup_comment_does_not_flag_a_catalog(self, repo):
        config = "# TODO(setup): replace the values below.\nwrite_prefix: s3://real/a\n"
        repo({"catalog/catalog.json": catalog("a"), "catalog.publish.yaml": config})
        assert check_repository(REPO, "a").status == VERIFIED

    def test_one_time_limit_covers_every_git_command(self, repo, monkeypatch):
        repo({"catalog.json": catalog("a")})
        monkeypatch.setattr(source, "CHECK_SECONDS", 0)
        assert check_repository(REPO, "a").status is None

    def test_a_timeout_after_the_clone_is_no_answer(self, repo, monkeypatch):
        repo({"catalog.json": catalog("a")})
        real = source._git

        def slow(home, *args, timeout):
            return real(home, *args, timeout=0 if "rev-parse" in args else timeout)

        monkeypatch.setattr(source, "_git", slow)
        assert check_repository(REPO, "a").status is None

    def test_a_template_in_another_folder_does_not_count(self, repo):
        repo(
            {
                "a/catalog.json": catalog("example-catalog"),
                "a/catalog.publish.yaml": SENTINEL_CONFIG,
                "b/catalog.json": catalog("b"),
            }
        )
        assert check_repository(REPO, "b").status == VERIFIED

    def test_a_repository_with_no_catalog(self, repo):
        repo({"README.md": "scripts only"})
        answer = check_repository(REPO, "parcels")
        assert answer == Answer(UNMATCHED, "has no catalog.json")

    def test_a_sibling_catalog_does_not_count(self, repo):
        repo({"other/catalog.json": catalog("other", vcs=REPO)})
        answer = check_repository(REPO, "parcels")
        assert answer.status == UNMATCHED
        assert "`parcels`" in answer.detail

    def test_a_link_back_counts_in_the_named_folder(self, repo):
        repo({"other/catalog.json": catalog("other", vcs=REPO.upper().replace("HTTPS", "https"))})
        assert check_repository(REPO, "parcels", folder="other").status == VERIFIED

    def test_the_named_folder_must_hold_the_catalog(self, repo):
        repo({"catalog/catalog.json": catalog("parcels")})
        answer = check_repository(REPO, "parcels", folder="elsewhere")
        assert answer == Answer(UNMATCHED, "has no catalog.json in the folder `elsewhere`")

    def test_reads_the_named_branch(self, repo):
        repo({"README.md": "docs"})
        repo({"catalog.json": catalog("parcels")}, branch="release/1")
        assert check_repository(REPO, "parcels").status == UNMATCHED
        assert check_repository(REPO, "parcels", ref="release/1").status == VERIFIED

    def test_reads_a_tag_style_branch(self, repo):
        repo({"README.md": "docs"})
        repo({"catalog.json": catalog("parcels")}, branch="catalog@1.2.0#a")
        assert check_repository(REPO, "parcels", ref="catalog@1.2.0#a").status == VERIFIED

    def test_a_missing_branch(self, repo):
        repo({"catalog.json": catalog("parcels")})
        answer = check_repository(REPO, "parcels", ref="gone")
        assert answer == Answer(UNMATCHED, "has no branch or tag `gone`")

    def test_a_ref_cannot_be_a_git_option(self, monkeypatch):
        monkeypatch.setattr(source, "Clone", lambda *a: pytest.fail("git ran"))
        assert check_repository(REPO, "a", ref="--upload-pack=x").status == UNMATCHED

    def test_an_empty_repository(self, repo):
        assert check_repository(REPO, "parcels").status == UNMATCHED

    def test_an_unreadable_catalog_is_skipped(self, repo):
        repo({"catalog.json": "{", "a/catalog.json": "[]", "b/catalog.json": catalog("b")})
        assert check_repository(REPO, "b").status == VERIFIED

    def test_too_many_catalogs_give_no_answer(self, repo, monkeypatch):
        monkeypatch.setattr(source, "MAX_CATALOGS_READ", 1)
        repo({"a/catalog.json": catalog("a"), "b/catalog.json": catalog("b")})
        assert check_repository(REPO, "b").status is None

    def test_the_placeholder_link_needs_no_clone(self, monkeypatch):
        monkeypatch.setattr(source, "Clone", lambda *a: pytest.fail("git ran"))
        assert check_repository("https://github.com/TODO(setup)", "a").status == TEMPLATE


@pytest.mark.parametrize(
    ("message", "status"),
    [
        # What git 2.x prints for github.com/wri/rural-land.
        (
            "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
            UNREACHABLE,
        ),
        ("fatal: repository 'https://github.com/o/r/' not found", UNREACHABLE),
        ("fatal: unable to access: The requested URL returned error: 404", UNREACHABLE),
        ("fatal: unable to access: The requested URL returned error: 503", None),
        ("fatal: unable to access: Could not resolve host: github.com", None),
        ("Command '['git']' timed out after 60 seconds", None),
    ],
)
def test_reads_the_reason_that_a_clone_failed(monkeypatch, message, status):
    def fail(*args):
        raise source.GitError(message)

    monkeypatch.setattr(source, "Clone", fail)
    assert check_repository(REPO, "a").status == status


def test_git_gets_no_credentials(monkeypatch, tmp_path):
    seen = {}

    def run(args, **kw):
        seen.update(kw["env"])
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setenv("GIT_ASKPASS", "helper")
    monkeypatch.setenv("SSH_ASKPASS", "helper")
    monkeypatch.setattr(source.subprocess, "run", run)
    source._git(str(tmp_path), "version", timeout=5)
    assert not {"GIT_ASKPASS", "SSH_ASKPASS"} & seen.keys()
    assert seen["HOME"] == str(tmp_path)
    assert seen["GIT_TERMINAL_PROMPT"] == "0"
    assert seen["GIT_ALLOW_PROTOCOL"] == "https:http"


def test_a_null_byte_in_the_link_is_no_answer():
    assert check_repository("https://github.com/o/r\0", "a").status is None


def test_a_missing_git_is_no_answer(monkeypatch):
    def run(*args, **kw):
        raise FileNotFoundError("git")

    monkeypatch.setattr(source.subprocess, "run", run)
    assert check_repository(REPO, "a").status is None


@responses.activate
@pytest.mark.parametrize(
    ("code", "status"), [(200, REACHABLE), (404, UNREACHABLE), (410, UNREACHABLE), (403, None)]
)
def test_the_issue_page(code, status):
    responses.add(responses.GET, f"{REPO}/issues", status=code)
    assert check_page(f"{REPO}/issues").status == status


@responses.activate
def test_an_issue_page_that_does_not_connect():
    assert check_page(f"{REPO}/issues") == Answer(None, "gave no answer")


@pytest.mark.parametrize("host", ["github..com", "a" * 64 + ".com"])
def test_a_malformed_host_is_no_answer(host):
    assert check_page(f"https://{host}/o/r/issues").status is None


def test_the_placeholder_issue_link():
    assert check_page("https://github.com/TODO(setup)/issues").status == UNREACHABLE


@pytest.fixture
def answers(monkeypatch):
    """What the two checks find. Records the arguments of the repository check."""
    found = {"vcs": Answer(VERIFIED), "issues": Answer(REACHABLE), "asked": None}

    def repository(href, catalog_id, *, ref=None, folder=None):
        found["asked"] = (href, catalog_id, ref, folder)
        return found["vcs"]

    monkeypatch.setattr(source, "check_repository", repository)
    monkeypatch.setattr(source, "check_page", lambda href: found["issues"])
    return found


def crawled(**vcs):
    return {
        "catalog_id": "parcels",
        "vcs": {"href": REPO, "status": None, **vcs},
        "issues": {"href": f"{REPO}/issues", "status": None},
    }


class TestCheckLinks:
    def test_records_both_answers(self, answers):
        result = crawled()
        assert check_links(result, {}) == []
        assert result["vcs"] == {"href": REPO, "status": VERIFIED}
        assert result["issues"] == {"href": f"{REPO}/issues", "status": REACHABLE}

    def test_the_entry_replaces_the_ref_and_folder(self, answers):
        result = crawled(ref="main", path="a")
        check_links(result, {"vcs_ref": "release", "vcs_path": "b/"})
        assert answers["asked"] == (REPO, "parcels", "release", "b")
        assert result["vcs"] == {"href": REPO, "ref": "release", "path": "b", "status": VERIFIED}

    def test_the_repository_root_is_a_folder(self, answers):
        result = crawled()
        check_links(result, {"vcs_path": "."})
        assert result["vcs"]["path"] == "."

    def test_a_problem_is_a_warning(self, answers):
        answers["vcs"] = Answer(UNREACHABLE, "is private or does not exist")
        answers["issues"] = Answer(UNREACHABLE, "answers HTTP 404")
        assert check_links(crawled(), {}) == [
            f"The repository `{REPO}` is private or does not exist.",
            f"The issue tracker `{REPO}/issues` answers HTTP 404.",
        ]

    def test_a_check_that_raises_is_a_warning(self, monkeypatch):
        def boom(*args, **kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(source, "check_repository", boom)
        monkeypatch.setattr(source, "check_page", boom)
        result = crawled()
        assert len(check_links(result, {})) == 2
        assert result["vcs"]["status"] is None
        assert result["issues"]["status"] is None

    def test_no_links_and_no_checks(self, answers):
        assert check_links({"vcs": None, "issues": None}, {}) == []
        assert answers["asked"] is None

    def test_entry_fields_without_a_link_warn(self, answers):
        assert "no `vcs` link" in check_links({"vcs": None}, {"vcs_path": "a"})[0]

    def test_no_answer_keeps_the_last_status(self, answers):
        answers["vcs"] = answers["issues"] = Answer(None, "gave no answer")
        previous = {
            "portolan_registry:vcs": {"href": REPO, "status": TEMPLATE},
            "portolan_registry:issues": {"href": f"{REPO}/issues", "status": REACHABLE},
        }
        result = crawled()
        check_links(result, {}, previous)
        assert result["vcs"]["status"] == TEMPLATE
        assert result["issues"]["status"] == REACHABLE

    def test_no_answer_about_another_folder_stays_null(self, answers):
        answers["vcs"] = Answer(None, "gave no answer")
        previous = {"portolan_registry:vcs": {"href": REPO, "path": "a", "status": VERIFIED}}
        result = crawled()
        check_links(result, {}, previous)
        assert result["vcs"]["status"] is None


class TestDrift:
    def test_reports_a_changed_and_a_dropped_link(self):
        previous = {
            "portolan_registry:vcs": {"href": "https://github.com/o/old"},
            "portolan_registry:issues": {"href": f"{REPO}/issues"},
        }
        assert link_drift({"vcs": {"href": REPO}, "issues": None}, previous) == [
            f"The vcs link changed from https://github.com/o/old to {REPO}.",
            f"The issues link changed from {REPO}/issues to no link.",
        ]

    @pytest.mark.parametrize("previous", [None, {}, {"portolan_registry:vcs": None}])
    def test_a_first_link_is_not_drift(self, previous):
        assert link_drift(crawled(), previous) == []
