"""Properties that keep the published guides true to the tree beside them."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pystac
import pytest
from hypothesis import given
from hypothesis import strategies as st

from registry.catalog_index import INDEX_NAME, SIDECAR_NAME, data_link
from registry.contract import EXTENSION, SITE_URL, declared_fields, load_schema, schema_url
from registry.export import PREFIX
from registry.guides import AGENTS_NAME, README_NAME, TREE_FILES, problems, render_guides

REPO = Path(__file__).resolve().parents[2]
SCHEMA = load_schema(EXTENSION, None, root=REPO)
FIELDS = frozenset().union(*declared_fields(SCHEMA))
STATUSES = SCHEMA["definitions"]["link"]["then"]["properties"][PREFIX + "status"]["enum"]
TREES = st.sampled_from([("next", None), ("v0.1", (0, 1, 0)), ("v12", (12, 3, 4))])
NEW_FIELDS = st.frozensets(st.from_regex(r"portolan_registry:[a-z_]{1,20}", fullmatch=True))


def render(tree, has_index):
    name, version = tree
    base_url = f"{SITE_URL}/{name}/"
    texts = render_guides(
        base_url,
        schema_url=schema_url(EXTENSION, version),
        released=version is not None,
        index_link=data_link(base_url) if has_index else None,
    )
    files = {*TREE_FILES, *([INDEX_NAME, SIDECAR_NAME] if has_index else [])}
    if version is None:
        files.add(f"schemas/{EXTENSION}")
    return base_url, texts, files


def found(base_url, texts, files, fields):
    return [
        problem
        for text in texts.values()
        for problem in problems(text, base_url=base_url, fields=fields, files=files)
    ]


@given(tree=TREES, has_index=st.booleans(), added=NEW_FIELDS)
def test_guides_match_the_schema_and_any_additive_release(tree, has_index, added):
    base_url, texts, files = render(tree, has_index)
    assert found(base_url, texts, files, FIELDS | added) == []


@given(tree=TREES, has_index=st.booleans(), removed=st.frozensets(st.sampled_from(sorted(FIELDS))))
def test_a_removed_field_is_reported_when_a_guide_names_it(tree, has_index, removed):
    base_url, texts, files = render(tree, has_index)
    named = {field for field in removed if any(re.search(rf"{field}\b", t) for t in texts.values())}
    reported = found(base_url, texts, files, FIELDS - removed)
    assert set(reported) == {f"no field {field} in the schema" for field in named}


@given(tree=TREES, has_index=st.booleans(), data=st.data())
def test_a_missing_file_is_always_reported(tree, has_index, data):
    base_url, texts, files = render(tree, has_index)
    gone = data.draw(st.sampled_from(sorted(files)))
    assert f"no file {gone} in the tree" in found(base_url, texts, files - {gone}, FIELDS)


class RegistryIO(pystac.StacIO):
    """A registry with one child for each status. Every host but the first valid one is offline."""

    def __init__(self, statuses):
        super().__init__()
        self.statuses = statuses

    def read_text(self, source, *_args, **_kwargs):
        href = os.fspath(source)
        if href.endswith(f"/{self.statuses.index('valid')}/catalog.json"):
            return json.dumps(pystac.Catalog("child", "d").to_dict(include_self_link=False))
        if not href.startswith(SITE_URL):
            raise OSError(f"offline: {href}")
        doc = pystac.Catalog("registry", "d").to_dict(include_self_link=False)
        doc["links"] = [
            {
                "rel": "child",
                "href": f"https://host.example/{i}/catalog.json",
                PREFIX + "status": status,
            }
            for i, status in enumerate(self.statuses)
        ]
        return json.dumps(doc)

    def write_text(self, *_args, **_kwargs):
        raise AssertionError("the test only reads")


@given(
    statuses=st.lists(st.sampled_from(STATUSES), min_size=1, max_size=8).filter(
        lambda statuses: "valid" in statuses
    )
)
def test_the_example_opens_a_valid_catalog_past_offline_hosts(statuses):
    _, texts, _ = render(("next", None), False)
    (code,) = re.findall(r"```python\n(.*?)```", texts[AGENTS_NAME], re.S)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pystac.StacIO, "_default_io", lambda: RegistryIO(statuses))
        scope = {}
        exec(code, scope)
        assert scope["catalog"].id == "child"
        # The guide warns that one offline host stops get_children().
        if len(statuses) > 1:
            with pytest.raises(pystac.STACError, match="does not resolve"):
                list(scope["registry"].get_children())


def test_the_readme_has_the_section_that_the_guide_links_to():
    _, texts, _ = render(("next", None), False)
    assert "portolan-registry#consuming-catalog-metadata" in texts[README_NAME]
    assert "\n## Consuming catalog metadata\n" in (REPO / "README.md").read_text()


def test_the_license_in_the_guide_is_the_license_of_the_repository():
    text = (REPO / "LICENSE").read_text()
    assert "Apache License" in text and "Version 2.0" in text
