import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from validate_entries import RERUN_STEP, Actor, EntryError, write_report

UPSTREAM_REPOSITORY_GUARD = "github.repository == 'portolan-sdi/portolan-registry'"
SYNCED_FROM_OPS = re.compile(r"synced from portolan-sdi/portolan-ops", re.IGNORECASE)


def synced_from_ops(text: str) -> bool:
    """Return True when the leading comment block marks the file as synced from ops."""
    header = []
    for line in text.splitlines():
        if not line.startswith("#"):
            break
        header.append(line)
    return bool(SYNCED_FROM_OPS.search("\n".join(header)))


def scheduled_workflows() -> list[tuple[Path, dict]]:
    """Return the scheduled workflows that this repo owns.

    portolan-ops owns the synced workflows, and each sync overwrites them.
    A contract on their content belongs in ops, or each sync pull request fails.
    """
    found = []
    for path in sorted(Path(".github/workflows").glob("*.y*ml")):
        text = path.read_text()
        if synced_from_ops(text):
            continue
        workflow = yaml.safe_load(text)
        # PyYAML resolves an unquoted `on` key to True.
        triggers = workflow.get("on", workflow.get(True, ()))
        if "schedule" in triggers:
            found.append((path, workflow))
    return found


def test_synced_from_ops_reads_the_header_only():
    assert synced_from_ops(
        "# Thin caller — synced from portolan-sdi/portolan-ops (ci/links.yml).\nname: Links\n"
    )
    assert not synced_from_ops(
        "name: Links\n# Thin caller — synced from portolan-sdi/portolan-ops.\n"
    )
    assert not synced_from_ops("# Registry workflow.\nname: Revalidate\n")


def test_scheduled_job_check_covers_the_registry_workflows():
    # Guard against a header match that skips every workflow.
    names = {path.name for path, _ in scheduled_workflows()}
    assert {"catalog-index.yml", "ci.yml", "revalidate.yml"} <= names


def test_scheduled_jobs_require_the_upstream_repository():
    for path, workflow in scheduled_workflows():
        for name, job in workflow["jobs"].items():
            condition = job.get("if", "").strip().removeprefix("${{").removesuffix("}}").strip()
            # Require the guard alone or conjoined with a parenthesized condition.
            assert re.fullmatch(
                rf"{re.escape(UPSTREAM_REPOSITORY_GUARD)}(?:\s*&&\s*\([^()]+\))?",
                condition,
            ), f"{path}: {name} must require the upstream repository"


def test_the_export_reaches_main_once_a_day():
    """Each export merge puts every open pull request behind main, which
    requires up-to-date branches. So one schedule proposes the export, and
    no push or merge does. A person can still start each workflow."""
    scheduled = []
    for path in sorted(Path(".github/workflows").glob("*.y*ml")):
        workflow = yaml.safe_load(path.read_text())
        steps = [step for job in workflow["jobs"].values() for step in job.get("steps", [])]
        if not any("propose-export" in step.get("uses", "") for step in steps):
            continue
        # PyYAML reads the `on` key as True.
        triggers = workflow[True]
        assert "workflow_dispatch" in triggers, path.name
        assert not {"push", "pull_request", "pull_request_target"} & set(triggers), path.name
        scheduled.extend((path.name, entry["cron"]) for entry in triggers.get("schedule", []))
    assert len(scheduled) == 1, scheduled
    name, cron = scheduled[0]
    assert name == "revalidate.yml"
    minute, hour, *days = cron.split()
    assert minute.isdigit() and hour.isdigit() and days == ["*", "*", "*"], cron


def test_auto_merge_runs_as_the_app():
    # A merge attributed to GITHUB_TOKEN raises no push event, so Publish
    # Registry Site and Refresh Site Cache never run after it.
    path = Path(".github/workflows/auto-merge.yml")
    workflow = yaml.safe_load(path.read_text())
    steps = workflow["jobs"]["auto-merge"]["steps"]

    token = next(step for step in steps if step.get("id") == "token")
    assert token["uses"].startswith("actions/create-github-app-token@")
    assert token["with"]["permission-contents"] == "write"
    assert token["with"]["permission-pull-requests"] == "write"

    merge = next(step for step in steps if step.get("name") == "Enable auto-merge")
    assert merge["env"]["GH_TOKEN"] == "${{ steps.token.outputs.token }}"

    permissions = workflow.get("permissions", {})
    assert all(level != "write" for level in permissions.values())


def test_auto_merge_leaves_dependency_updates_alone():
    """A hold turns auto-merge off. Dependency updates merge on their checks."""
    path = Path(".github/workflows/auto-merge.yml")
    steps = yaml.safe_load(path.read_text())["jobs"]["auto-merge"]["steps"]
    script = next(step for step in steps if step.get("id") == "pr")["with"]["script"]
    for bot in ("portolan-renovate[bot]", "portolan-ops-sync[bot]"):
        assert f"'{bot}'" in script, bot
    # The bot check must come before the first hold, or a hold fires first.
    assert script.index("dependencyBots.includes") < script.index("hold('")


def test_the_site_refreshes_after_a_successful_deploy():
    """The site reads the release tree, so a refresh before the deploy ends
    or after a failed deploy would read the previous files."""
    jobs = yaml.safe_load(Path(".github/workflows/pages.yml").read_text())["jobs"]
    assert jobs["deploy"]["needs"] == "build"
    assert jobs["refresh"]["needs"] == ["build", "deploy"]
    assert jobs["refresh"]["if"] == (
        "${{ !cancelled() && needs.deploy.result == 'success'"
        " && (github.event_name != 'workflow_dispatch' || inputs.refresh) }}"
    )
    # A newer push can cancel a queued run that carried an export, so every
    # deploy refreshes. No step may skip on what this one push changed.
    assert all("if" not in step for step in jobs["refresh"]["steps"])
    assert jobs["deploy"]["permissions"] == {"pages": "write", "id-token": "write"}


def test_the_refresh_waits_for_the_cdn():
    """The CDN keeps each file for up to 600 seconds after a deploy."""
    jobs = yaml.safe_load(Path(".github/workflows/pages.yml").read_text())["jobs"]
    assert jobs["build"]["outputs"] == {
        "generated": "${{ steps.published.outputs.generated }}",
        "indexes": "${{ steps.published.outputs.indexes }}",
    }
    names = [step.get("name") for step in jobs["refresh"]["steps"]]
    wait = names.index("Wait for the CDN to serve the export")
    assert wait < names.index("Refresh portolan-sdi.org catalog cache")
    run = jobs["refresh"]["steps"][wait]["run"]
    assert "https://registry.portolan-sdi.org/$path" in run
    # Thirteen checks one minute apart outlast one 600 second cache period.
    assert "seq 1 13" in run and "sleep 60" in run


def test_the_deploy_and_ci_build_the_same_site():
    for name, job, runner in (
        ("pages.yml", "build", "uv run --frozen --group site"),
        ("ci.yml", "site-build", "uv run --no-sync"),
    ):
        build = f"{runner} scripts/build_site.py --out _site"
        assert any(step.get("run") == build for step in _steps(name, job)), name


def test_the_deploy_and_ci_build_from_the_full_history():
    """The growth charts read every export commit. A shallow clone fails the build."""
    for name, job in (("pages.yml", "build"), ("ci.yml", "site-build")):
        checkout = next(
            step
            for step in _steps(name, job)
            if step.get("uses", "").startswith("actions/checkout@")
        )
        assert checkout["with"]["fetch-depth"] == 0, name


def test_ci_keeps_the_built_site():
    """A consumer can try a contract change from the PR run before it deploys."""
    upload = next(
        step
        for step in _steps("ci.yml", "site-build")
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    assert upload["with"]["path"] == "_site/"


def test_the_contract_check_reads_the_base_branch():
    workflow = yaml.safe_load(Path(".github/workflows/ci.yml").read_text())
    job = workflow["jobs"]["site-build"]
    checkout = job["steps"][0]
    assert checkout["with"]["fetch-depth"] == 0
    contract = next(step for step in job["steps"] if step.get("name") == "Contract Version")
    assert '--base-ref "origin/$BASE_REF"' in contract["run"]
    # A paths filter would leave a required check pending on most PRs.
    # PyYAML reads the `on` key as True.
    pull_request = workflow[True]["pull_request"] or {}
    assert "paths" not in pull_request


def _steps(name, job):
    workflow = yaml.safe_load(Path(f".github/workflows/{name}").read_text())
    return workflow["jobs"][job]["steps"]


def test_every_validating_workflow_installs_both_validators():
    # Without rashid the gate fails every new entry, and the nightly
    # publishes null for every catalog. Both must ship with the step that
    # runs them.
    for name, job, script in [
        ("validate.yml", "validate", "scripts/validate_entries.py"),
        ("revalidate.yml", "revalidate", "scripts/revalidate_all.py"),
        ("publish.yml", "publish", "scripts/publish_export.py"),
    ]:
        steps = _steps(name, job)
        runs = [step.get("run", "") for step in steps]
        assert any("npm ci --prefix scripts/stac-node-validator" in run for run in runs), name
        node = next(s for s in steps if s.get("uses", "").startswith("actions/setup-node@"))
        assert int(str(node["with"]["node-version"]).split(".")[0]) >= 22, name
        crawl = next(run for run in runs if script in run)
        assert "--group validators" in crawl, name


def test_the_gate_reads_the_export_from_the_base_branch():
    # The export decides which entries skip the validators. A pull request
    # can edit its own copy, so the gate must not read it.
    runs = [step.get("run", "") for step in _steps("validate.yml", "validate")]
    assert any(
        'git show "origin/$BASE_REF:exports/catalogs.json" > base-export.json' in run
        for run in runs
    )
    gate = next(run for run in runs if "scripts/validate_entries.py" in run)
    assert "--export base-export.json" in gate


def test_every_crawling_job_has_a_timeout():
    # One host that stalls must not hold a runner for the 6 hour default.
    # The bound leaves room for a catalog of 135,914 documents.
    for name, job in [
        ("validate.yml", "validate"),
        ("revalidate.yml", "revalidate"),
        ("publish.yml", "publish"),
    ]:
        workflow = yaml.safe_load(Path(f".github/workflows/{name}").read_text())
        assert 0 < workflow["jobs"][job]["timeout-minutes"] <= 300, name


def test_a_validator_stops_before_the_gate_job_does():
    # A validator that hangs must end with a report the notifier can read.
    # The job limit ends the run with no report at all.
    from registry.validators import TIMEOUT_SECONDS

    workflow = yaml.safe_load(Path(".github/workflows/validate.yml").read_text())
    assert TIMEOUT_SECONDS < workflow["jobs"]["validate"]["timeout-minutes"] * 60


def test_both_issue_forms_reach_the_submitter_notice():
    workflow = yaml.safe_load(Path(".github/workflows/notify-feedback.yml").read_text())
    job = workflow["jobs"]["notify"]
    for label in ("catalog-feedback", "catalog-removal"):
        assert f"'{label}'" in job["if"]
    notify = next(step for step in job["steps"] if step.get("id") == "notify")
    assert notify["env"]["LABEL"] == "${{ github.event.label.name }}"
    assert notify["env"]["ISSUE_AUTHOR"] == "${{ github.event.issue.user.login }}"
    assert '--form "$form"' in notify["run"]
    # The label reaches the script through env, never interpolated into run.
    assert "${{" not in notify["run"]


def test_the_gate_reads_registry_id_history_from_the_base_branch():
    """A draft commit inside the pull request must not retire an ID (#242)."""
    validate = next(
        step
        for step in _steps("validate.yml", "validate")
        if "scripts/validate_entries.py" in step.get("run", "")
    )
    assert validate["env"]["BASE_REF"] == "${{ github.event.pull_request.base.ref }}"
    assert '--base-ref "origin/$BASE_REF"' in validate["run"]


def _run_step(name, job, step_name, cwd, env, prelude=""):
    """Run the shell of one step as the runner does, and return its output."""
    step = next(step for step in _steps(name, job) if step.get("name") == step_name)
    # Event values reach the script through env, never interpolated into run.
    assert "${{" not in step["run"]
    assert set(env) <= set(step["env"])
    return subprocess.run(
        ["bash", "-e", "-c", prelude + step["run"]],
        cwd=cwd,
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        check=True,
    ).stdout


@pytest.mark.parametrize(
    ("author", "branch", "expected"),
    [
        ("portolan-registry-bot[bot]", "add-parcels-1796349588857", True),
        ("portolan-registry-bot[bot]", "bot/export", False),
        ("someone", "add-parcels", False),
        # A manual run has no pull request.
        ("", "", False),
    ],
)
def test_the_gate_knows_a_registry_page_submission(tmp_path, author, branch, expected):
    env = {"PR_AUTHOR": author, "HEAD_REF": branch, "BASE_REF": "main", "APPROVED": "false"}
    stub = 'uv() { printf "%s\\n" "$@"; }\n'
    args = _run_step("validate.yml", "validate", "Validate changed catalogs", tmp_path, env, stub)
    assert ("--web-form" in args.splitlines()) is expected
    # An unset option must not reach the script as an empty argument.
    assert "" not in args.splitlines()


def _comment(tmp_path, report, conclusion="failure"):
    (tmp_path / "outcome").mkdir()
    if report is not None:
        (tmp_path / "outcome/report.json").write_text(report)
    env = {"CONCLUSION": conclusion, "RUN_URL": "https://example.org/run"}
    _run_step("notify-pr.yml", "report", "Write the comment", tmp_path, env)
    return (tmp_path / "comment.md").read_text()


def test_the_failure_comment_gives_each_error_its_next_step(tmp_path):
    # The real report, so the gate and the notifier cannot drift apart.
    fix = "Fix the catalog."
    errors = [
        EntryError("a.yaml: rashid R-1 (1 finding): text\n  - `an example`", Actor.PUBLISHER, fix),
        EntryError("a.yaml: Gone.", Actor.MAINTAINER, "Approve $(id)."),
        EntryError("a.yaml: rashid R-2: usage\nbad option $(id)", Actor.PUBLISHER, fix),
    ]
    write_report(tmp_path / "real.json", errors, ["a.yaml: private"])
    assert _comment(tmp_path, (tmp_path / "real.json").read_text()) == (
        "## Catalog validation failed\n\n"
        f"**Catalog publisher:** {fix} {RERUN_STEP}\n\n"
        "- a.yaml: rashid R-1 (1 finding): text\n  - `an example`\n"
        "- a.yaml: rashid R-2: usage\n  bad option $(id)\n\n"
        "**Maintainer:** Approve $(id).\n\n"
        "- a.yaml: Gone.\n\n\n"
        "### Warnings\n\n- a.yaml: private\n\n"
        "Warnings do not block this pull request.\n\n"
        "[Full log](https://example.org/run)\n"
    )


def test_the_failure_comment_reads_an_older_report(tmp_path):
    report = json.dumps({"errors": ["a.yaml: one\n  - `an example`", "a.yaml: two"]})
    comment = _comment(tmp_path, report)
    assert "\n- a.yaml: one\n  - `an example`\n- a.yaml: two\n\n[Full log]" in comment


@pytest.mark.parametrize("report", [None, "", "{", "[]", '{"errors": null}', '{"errors": [1]}'])
def test_the_failure_comment_survives_a_missing_or_malformed_report(tmp_path, report):
    comment = _comment(tmp_path, report)
    assert "\n- The run ended before it recorded a reason. Ask a maintainer" in comment


def test_the_success_comment_lists_no_error(tmp_path):
    comment = _comment(tmp_path, '{"ok": true, "errors": [], "warnings": []}', "success")
    assert comment == "## Catalog validation passed\n\n[Full log](https://example.org/run)\n"


def _index_branch_of(steps):
    """The branch that a step names in its `BRANCH` variable."""
    return next(step["env"]["BRANCH"] for step in steps if "BRANCH" in step.get("env", {}))


def test_the_deploy_and_ci_fetch_the_catalog_index_before_the_build():
    """The index is not on main, so a build without the fetch publishes none."""
    for name, job in (("pages.yml", "build"), ("ci.yml", "site-build")):
        steps = _steps(name, job)
        fetch = next(
            i
            for i, step in enumerate(steps)
            if step.get("uses") == "./.github/actions/fetch-catalog-index"
        )
        build = next(i for i, step in enumerate(steps) if "build_site.py" in step.get("run", ""))
        assert fetch < build, name


def test_the_index_workflow_and_the_fetch_name_one_branch():
    from registry.catalog_index import INDEX_BRANCH, INDEX_NAME, INDEX_PATH

    action = yaml.safe_load(Path(".github/actions/fetch-catalog-index/action.yml").read_text())
    fetch = action["runs"]["steps"]
    assert _index_branch_of(fetch) == INDEX_BRANCH
    assert f"FETCH_HEAD:{INDEX_NAME}" in fetch[0]["run"]
    # Only a missing branch lets the step pass with no file. Exit code 2 of
    # ls-remote means that the branch does not exist.
    assert "git ls-remote --exit-code --heads origin" in fetch[0]["run"]
    assert '"$status" -eq 2' in fetch[0]["run"]
    assert f'mv "$RUNNER_TEMP/{INDEX_NAME}" {INDEX_PATH}' in fetch[0]["run"]

    publish = _steps("catalog-index.yml", "publish")
    assert _index_branch_of(publish) == INDEX_BRANCH
    push = next(step for step in publish if "BRANCH" in step.get("env", {}))
    assert f"git add {INDEX_NAME}" in push["run"]
    # One commit replaces the branch, so the branch keeps no history.
    assert 'git init --quiet --initial-branch "$BRANCH"' in push["run"]
    assert "git push --force" in push["run"]


def test_the_index_workflow_publishes_only_a_changed_index():
    from registry.catalog_index import INDEX_PATH

    workflow = yaml.safe_load(Path(".github/workflows/catalog-index.yml").read_text())
    assert workflow["permissions"] == {"contents": "read"}
    # PyYAML reads the `on` key as True.
    assert workflow[True]["schedule"]
    build = workflow["jobs"]["build"]
    assert 0 < build["timeout-minutes"] <= 60
    assert "permissions" not in build
    assert build["outputs"] == {"changed": "${{ steps.build.outputs.changed }}"}
    names = [step.get("name") for step in build["steps"]]
    # The build compares with the published index, so the fetch comes first.
    assert names.index("Fetch the published index") < names.index("Build the index")
    run = next(step for step in build["steps"] if step.get("id") == "build")["run"]
    assert "uv run --frozen --group site scripts/build_catalog_index.py" in run
    # The run page shows the catalogs with a problem, also on a run that passes.
    assert '--summary "$GITHUB_STEP_SUMMARY" --annotate' in run
    assert f"sha256sum {INDEX_PATH}" in run
    upload = next(step for step in build["steps"] if step.get("name") == "Upload the index")
    assert upload["if"] == "steps.build.outputs.changed == 'true'"
    assert upload["with"]["path"] == str(INDEX_PATH)

    publish = workflow["jobs"]["publish"]
    assert publish["needs"] == "build"
    assert publish["if"] == (
        f"{UPSTREAM_REPOSITORY_GUARD} && (needs.build.outputs.changed == 'true')"
    )
    # Only the job that reads no outside document can write.
    assert publish["permissions"] == {"contents": "write", "actions": "write"}
    assert all("uses" not in step or "checkout" not in step["uses"] for step in publish["steps"])
    deploy = publish["steps"][-1]
    # The export did not change, so the deploy does not refresh portolan-sdi.org.
    assert deploy["run"] == (
        'gh workflow run pages.yml --repo "$GITHUB_REPOSITORY" --ref main -f refresh=false'
    )
    pages = yaml.safe_load(Path(".github/workflows/pages.yml").read_text())
    refresh = pages[True]["workflow_dispatch"]["inputs"]["refresh"]
    assert refresh["type"] == "boolean" and refresh["default"] is True
    # The deploy needs a manual trigger on the Pages workflow.
    pages = yaml.safe_load(Path(".github/workflows/pages.yml").read_text())
    assert "workflow_dispatch" in pages[True]


def test_the_feedback_workflow_runs_trusted_code_with_a_narrow_token():
    workflow = yaml.safe_load(Path(".github/workflows/catalog-feedback.yml").read_text())
    assert workflow["permissions"] == {"contents": "read"}
    find, evaluate = workflow["jobs"]["find"], workflow["jobs"]["evaluate"]
    assert find["permissions"] == {"pull-requests": "read"}
    assert evaluate["permissions"] == {
        "contents": "read",
        "pull-requests": "read",
        "statuses": "write",
    }
    # The token can write, so the job must never check out the pull request.
    assert evaluate["steps"][0]["with"] == {
        "ref": "${{ github.event.repository.default_branch }}",
        "persist-credentials": False,
    }
    # A fork names its own branch, so event values reach the shell through env.
    steps = find["steps"] + evaluate["steps"]
    assert all("${{" not in step.get("run", "") for step in steps)


def test_the_feedback_workflow_reports_on_every_pull_request():
    """A required status that a filter skips blocks the pull request forever."""
    # PyYAML reads the `on` key as True.
    triggers = yaml.safe_load(Path(".github/workflows/catalog-feedback.yml").read_text())[True]
    assert triggers == {
        "workflow_run": {"workflows": ["Validate Catalogs"], "types": ["requested", "completed"]},
        "issue_comment": {"types": ["created", "edited"]},
    }
    # The gate stands in for the push, so it must run on each one.
    gate = yaml.safe_load(Path(".github/workflows/validate.yml").read_text())
    assert gate["name"] == "Validate Catalogs"
    assert gate[True]["pull_request"] is None


def test_no_workflow_uses_the_trigger_that_github_blocks():
    """`pull_request_target` fails at startup under the default policy."""
    for path in Path(".github/workflows").glob("*.y*ml"):
        assert "pull_request_target" not in yaml.safe_load(path.read_text())[True], path.name


def test_no_job_takes_the_name_of_the_feedback_status():
    """A job reports a check run under its name, and would pass while the status waits."""
    from check_catalog_feedback import CONTEXT

    for path in Path(".github/workflows").glob("*.y*ml"):
        for key, job in yaml.safe_load(path.read_text())["jobs"].items():
            assert CONTEXT not in (key, job.get("name")), path.name


def test_the_feedback_workflow_and_script_name_one_grader():
    from check_catalog_feedback import GRADER_ID

    jobs = yaml.safe_load(Path(".github/workflows/catalog-feedback.yml").read_text())["jobs"]
    assert f"github.event.comment.user.id == {GRADER_ID}" in jobs["find"]["if"]
    # Both events share one group for each pull request. An older evaluation
    # could otherwise write its status last.
    assert jobs["evaluate"]["concurrency"] == {
        "group": "catalog-feedback-${{ needs.find.outputs.number }}",
        "cancel-in-progress": False,
    }


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"COMMENTED": "7"}, "7"),
        ({"HEAD_SHA": "new", "HEAD_REPO": "fork/r"}, "8"),
        # The branch moved on, or the repository is another fork.
        ({"HEAD_SHA": "old", "HEAD_REPO": "fork/r"}, ""),
        ({"HEAD_SHA": "new", "HEAD_REPO": "other/r"}, ""),
        # GitHub sends no head repository when the fork is deleted.
        ({"HEAD_SHA": "gone", "HEAD_REPO": ""}, ""),
    ],
)
def test_the_feedback_workflow_finds_the_pull_request(tmp_path, env, expected):
    pulls = [
        {"number": 8, "head": {"sha": "new", "repo": {"full_name": "fork/r"}}},
        {"number": 9, "head": {"sha": "gone", "repo": None}},
    ]
    (tmp_path / "pulls.json").write_text(json.dumps(pulls))
    # The real filter runs, on a list from a file.
    stub = 'gh() { jq -r "${@: -1}" pulls.json; }\n'
    env = {"COMMENTED": "", "HEAD_SHA": "", "HEAD_REPO": ""} | env
    env |= {"REPO": "o/r", "BASE": "main", "HEAD_OWNER": "fork", "HEAD_BRANCH": "add"}
    script = next(s for s in _steps("catalog-feedback.yml", "find") if s.get("id") == "pr")["run"]
    output = tmp_path / "output"
    subprocess.run(
        ["bash", "-e", "-c", stub + script],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output), **env},
        check=True,
    )
    assert output.read_text() == f"number={expected}\n"
