# Portolan registry

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

The Portolan registry brings independently hosted [Portolan](https://github.com/portolan-sdi/portolan-spec) catalogs into one searchable network. Catalog owners keep their data in their own storage. Submit your Portolan catalog to help other users find and search it.

**[Browse registered catalogs](https://www.portolan-sdi.org/registry)**, use the [registry plugin](https://plugins.qgis.org/plugins/portolan_registry_qgis/) for QGIS, or [download catalog metadata](https://registry.portolan-sdi.org/) for your own tools.

## Quickstart

1. Publish a publicly accessible catalog that follows the [Portolan specification](https://github.com/portolan-sdi/portolan-spec).
2. Run [rashid](https://github.com/portolan-sdi/rashid) and [stac-node-validator](https://github.com/m-mohr/stac-node-validator), then review your catalog with the [catalog grader skill](https://github.com/portolan-sdi/portolan-skills/blob/main/skills/catalog-grader/SKILL.md). Fix the validation errors and use the grade to improve your catalog before submission.
3. Open the [registry page](https://www.portolan-sdi.org/registry) and submit your root `catalog.json` URL and an email address.

You can also submit through GitHub. Fork this repository, add `catalogs/your-catalog.yaml`, and open a pull request:

```yaml
url: https://example.org/catalog.json
submitter_email: you@example.org
```

Use the address of the `catalog.json` file itself. The registry rejects a URL that contains `#`, such as a SpatioTemporal Asset Catalog (STAC) Browser link, because a server never receives the part after `#`.

Choose a unique filename. The registry also rejects URLs that another entry already uses. It extracts the remaining metadata from your catalog.

The registry uses your email address to notify you about validation failures and catalog feedback. The [`catalogs/`](./catalogs) directory lists your address publicly, but the JSON registry excludes it.

## What happens when you submit a catalog

Submitting through the registry page creates a pull request in this repository. Each submission receives two checks:

- **Deterministic validation.** `rashid` checks Portolan requirements, and `stac-node-validator` checks STAC core and extension schemas. These checks read a copy of your catalog metadata. They do not download or validate the data assets.
- **Catalog grade.** A Codex agent runs the catalog grader skill and posts a comment with its grade, findings, and suggested fixes. This integration is new, and its output can change.

New catalogs must pass deterministic validation before they enter the registry. They also need a grade of B or better from the agent. The `Catalog feedback posted` status on your pull request shows whether the grade passes. If your grade is below B, fix the findings in the grade comment, then ask for a new grade in a comment on the pull request. The status changes when the new grade is posted. If validation fails, a comment on the pull request lists each error and its next step. Fix the reported errors, then update your submission in the same way that you submitted it:

- **GitHub pull request.** Push a commit that fixes your entry file. If you fixed the hosted catalog instead, push any commit, or close and reopen the pull request, to run the check again.
- **Registry page.** Submit the form on the [registry page](https://www.portolan-sdi.org/registry) again. This creates a new pull request, and a maintainer closes the old one.

After your submission passes validation and a maintainer merges it, the registry publishes its metadata in [`exports/catalogs.json`](./exports/catalogs.json). The registry updates this file once a day, so your catalog usually appears on the registry page within a day of the merge. Scheduled checks revisit registered catalogs and notify submitters about failures.

Each night, the registry checks catalog metadata with `rashid` and `stac-node-validator`. If a catalog you registered fails validation, the Monday check includes it in a weekly email with the failed rules and examples. You receive one email for all your catalogs that fail that check. When a catalog passes validation, the emails stop including it. Validation errors leave your catalog listed with status `valid`, unless its status is `deprecated`.

In the [JSON registry](./exports/catalogs.json), `portolan_registry:stac_valid` records the validation result. The `portolan_registry:stac_invalid_since` field records when the registry first detected the current failure. A passing check sets `portolan_registry:stac_valid` to `true` and clears the failure timestamp.

Your catalog's registry ID is its filename without `.yaml`, such as `city-of-example-parcels`. Use lowercase letters and digits, with single hyphens between groups. Choose an ID that identifies your catalog, because validation rejects generic IDs such as `main` or `catalog`. The registry page takes the ID from the `id` in your root `catalog.json`. If that `id` is generic, enter another one on the page. Once a maintainer merges your submission, you cannot change the ID or reuse it for another catalog. The registry reads the title from your catalog, so the ID does not need to match the title.

### Link your repository and issue tracker

If your catalog's source is in a public Git repository, add `vcs` and `issues` links to the root `catalog.json`. See [git-backed catalogs](https://github.com/portolan-sdi/portolan-spec/blob/main/specs/best-practices/git-backed-catalogs.md) for an example. The registry publishes them as `portolan_registry:vcs` and `portolan_registry:issues`.

At submission and each night, the registry checks that both links are public. It also checks that the repository contains a `catalog.json` with the same `id` as your published catalog. A problem, such as a private repository or an unedited template, appears as a warning and in the link's `status`. It doesn't fail your submission or change your catalog's status.

If the source isn't on the default branch, or the repository holds several catalogs, add these optional fields to your entry file:

```yaml
vcs_ref: release
vcs_path: catalogs/parcels
```

## Remove or deprecate a catalog

You can request removal or deprecation even if someone else registered the catalog.

1. Open a [removal or deprecation request](https://github.com/portolan-sdi/portolan-registry/issues/new?template=catalog-removal.yml). Include the catalog ID, your relationship to the catalog, and your reason.
2. Open a pull request that links to your request. Delete `catalogs/<id>.yaml` to remove the listing, or add `deprecated: true` to mark it as deprecated.

Deprecated catalogs stay listed and can point to a replacement. See the [entry schema](./schema/entry.schema.json) for optional fields.

The registry emails the person who registered the catalog, and a maintainer reviews your request. If someone else registered it, they have 14 days to object, except for requests involving spam or legal concerns.

Nightly checks mark unreachable catalogs `stale`, then `removed` after 30 days without recovery. Deprecated catalogs also fail on validation errors. These status changes preserve entry files and export links. Nightly checks skip removed catalogs. To restore one, update its entry file in a pull request. The next nightly check reads the catalog again, and its status returns to `valid` when it passes.

## Report a bug

For registry problems, open a [bug report](https://github.com/portolan-sdi/portolan-registry/issues/new?template=bug_report.yml). Include the catalog URL, what you expected, and the steps and output that show the failure.

For problems with a registered catalog's data or documentation, use [catalog feedback](https://github.com/portolan-sdi/portolan-registry/issues/new?template=catalog-feedback.yml). Include the catalog ID: its filename in `catalogs/` without `.yaml`. The registry emails your feedback to the catalog's submitter.

## Consuming catalog metadata

Your tools can read registry metadata from [registry.portolan-sdi.org](https://registry.portolan-sdi.org/). Each release line has its own directory. For the 0.1 line, read this URL:

```text
https://registry.portolan-sdi.org/v0.1/catalog.json
```

STAC clients such as [PySTAC](https://pystac.readthedocs.io/) can open this URL and follow its links to the registered catalogs.

### Available files

Each release line directory, such as `v0.1/`, contains these files:

- **`catalog.json`**: A STAC catalog with one child link for each registered catalog. The `portolan_registry:*` fields on each link contain the registry metadata.
- **`catalogs.json`**: The same child links under the original filename. Tools that already read this file can continue to use it.
- **`README.md`** and **`AGENTS.md`**: Guides for people and AI agents. `catalog.json` links to both.
- **`catalogs.parquet`**: The same child links as a GeoParquet 1.1 file, with one row for each catalog. The geometry column holds the bounding boxes of the catalog's collections.
- **`coverage/index.json`**: An index of the geographic coverage files. Each coverage file lists the bounding boxes of one catalog's collections.
- **`collections.parquet`**: An experimental catalog index as a GeoParquet 1.1 file. It has one row for each catalog and each collection in every registered catalog.
- **`collections.meta.json`**: The date, SHA-256 checksum, and covered hosts of `collections.parquet`.

#### What the checks and counts cover

These fields on each child link show how much of a catalog the registry read:

- **`portolan_registry:validation_scope`**: The number of catalogs, collections, and items that the catalog links, how many of them the registry checked, and the version of each validator. `rashid` applies the [Portolan rules](https://github.com/portolan-sdi/rashid/blob/main/docs/rules.md), and `stac-node-validator` applies the STAC core and extension schemas. The registry doesn't check a document outside the root catalog's directory.
- **`portolan_registry:has_readme`** and **`portolan_registry:has_agents_md`**: Whether the root catalog links these files. The registry doesn't report the files of nested catalogs and collections here.
- **`portolan_registry:item_count`**: The `item` links of each collection. If a collection has none, the registry uses the row count that its item mirror declares.
- **`portolan_registry:feature_count_collections`**: How many collections declare a row count. `portolan_registry:feature_count` is the sum over these collections. It is null when no collection declares a row count.
- **`portolan_registry:total_size_partial`**: Whether `portolan_registry:total_size_bytes` is too low because the registry couldn't read every item or some assets declare no size.
- **`portolan_registry:assets_without_size`**: How many collection assets declare no size. `portolan_registry:total_size_bytes` leaves them out.

The [extension schema](./schema/extension.json) defines every field.

#### Catalog index

Use `collections.parquet` to search the collections of all registered catalogs with one query. The file follows the catalog index layout in the [incubating Portolan specification](https://github.com/portolan-sdi/portolan-spec/blob/main/specs/incubating/stac-geoparquet.md). `catalog.json` and `catalogs.json` link to the file with `rel: "data"` and `type: "application/vnd.apache.parquet"`.

The registry adds these columns:

| Column | Content |
|---|---|
| `doi` | The DOI of the data, from `sci:doi`. |
| `publication_dois` | The DOIs of works about the data, from `sci:publications`. |
| `producers` | The names of the providers with the `producer` role. |
| `portolan_registry:id` | The registry ID of the registered catalog that contains the row. Join the row to `catalogs.parquet` on this column to get the registry metadata of that catalog. |
| `portolan_registry:last_crawled` | The start of the last nightly build that read the document. |

The row of a registered catalog has an empty `parents` list. The DOI columns hold lowercase DOIs without a `https://doi.org/` or `doi:` prefix. A column is null when the document doesn't declare a usable value.

Before you mirror a dataset, search for an existing mirror by DOI or by producer. This DuckDB query finds a DOI:

```sql
SELECT "portolan_registry:id", title, href
FROM read_parquet(
  'https://registry.portolan-sdi.org/v0.1/collections.parquet')
WHERE doi = '10.5281/zenodo.10068479';
```

To search by producer, use this condition instead:

```sql
WHERE list_contains(producers, 'City of Philadelphia')
```

A nightly workflow reads every registered catalog. When a catalog or a part of one doesn't answer, the file keeps the earlier rows, and `portolan_registry:last_crawled` shows how old they are. The time is null when the registry doesn't know it.

`collections.meta.json` describes the file. `generated_at` is its date, `sha256` is its checksum, and `coverage.hosts` counts the registered catalogs on each host.

The index covers registered catalogs only, so a search with no result doesn't prove that no mirror exists. It doesn't cover these hosts:

- **Data repositories**: Zenodo, Figshare, Dataverse, Dryad, and Hugging Face.
- **Cloud data programs**: the Registry of Open Data on AWS, Google Earth Engine, and Microsoft Planetary Computer.
- **Any other host** that `coverage.hosts` doesn't list.

It also doesn't cover unregistered data on a host that it does list, such as other Source Cooperative products.

The layout is experimental, and the compatibility rules in the next section don't apply to it. Read the catalog JSON when the file is missing.

### Schema compatibility

The schema version applies to the **structure of the published metadata**, not to the catalogs. The registry adds, updates, and removes catalogs with no change to the schema version.

Each release belongs to a release line, such as `v0.1/`:

- A **compatible release** adds fields to the current line and keeps the name, type, and meaning of each current field. Your tool must ignore any field that it does not recognize.
- A **breaking release** starts a new line in a new directory, such as `v0.2/`. When the breaking release deploys, every URL under the previous line's directory returns HTTP 404.

Maintainers announce each breaking release before it deploys. They post in the [Portolan Google Group](https://groups.google.com/g/portolan) and the [Portolan channel](https://cloudnativegeo.slack.com/archives/C0A1JBH9529) in Cloud-Native Geo Slack. Follow one of these channels, then move your tool to the new line before the release deploys.

For production tools, read a released line that [registry.portolan-sdi.org](https://registry.portolan-sdi.org/) lists. The `next/` directory shows unreleased changes, and a change there can break your tool at any time.

Each published JSON file except `collections.meta.json` declares the URL of its schema. See the [schema guide](./schema/README.md) for schema definitions, compatibility rules, and release instructions.

This repository also keeps the older [`exports/catalogs.json`](./exports/catalogs.json). Its schema has no version.

## License

This repository uses the [Apache License 2.0](./LICENSE). Registered datasets keep their own licenses. Check the license of each catalog before you use it.

<!-- ops-sync:begin — synced from portolan-sdi/portolan-ops. Edit there. -->
[![CI by RunsOn](https://img.shields.io/badge/CI%20by-RunsOn-blue)](https://runs-on.com/)
<!-- ops-sync:end -->
