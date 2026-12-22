# Registry contract changelog

This changelog lists each version of the registry contract: the extension
schema `extension.json` and the coverage schema `coverage.json`. It follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the versions
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html). An
unreleased heading also names its version, such as `## [0.1.1] - Unreleased`.

For versioning rules and instructions to change or release a schema, see
the [schema guide](./README.md). The `Contract Version` check reads the first
`## [X.Y.Z]` heading in this file.

## [0.2.0] - Unreleased

### Added

- `portolan_registry:vcs` on each child link. It holds the repository that
  the catalog declares, an optional branch and folder, and the result of the
  registry's check.
- `portolan_registry:issues` on each child link. It holds the issue tracker
  that the catalog declares and whether the page is public.
- `portolan_registry:validation_scope` on each child link. It holds the number
  of documents that the catalog links, the number that the registry checked,
  and the version of each validator.
- `portolan_registry:assets_without_size` on each child link. It counts the
  collection assets that `portolan_registry:total_size_bytes` leaves out.
- `portolan_registry:feature_count_collections` on each child link. It holds
  the number of collections that declare `table:row_count`.
- `portolan_registry:total_size_partial` on each child link. It is true when
  `portolan_registry:total_size_bytes` is too low.
- Descriptions of `portolan_registry:collection_count`,
  `portolan_registry:feature_count`, `portolan_registry:asset_count`,
  `portolan_registry:has_agents_md`, and `portolan_registry:has_readme`.

### Changed

- `portolan_registry:feature_count` is null when no collection declares
  `table:row_count`. The field had the value 0 before. `v0.1/` keeps the 0.
- `portolan_registry:total_size_bytes` includes the assets of items, and each
  asset URL counts once. `v0.1/` also shows the new totals.

### Fixed

- `portolan_registry:item_count` now includes the items of a collection that
  links no items and publishes an item mirror with a `table:row_count`. The
  count was zero for such a collection. An item mirror with no row count now
  sets `portolan_registry:counts_partial`.

## [0.1.0] - 2026-10-30

### Added

- The extension schema, which defines registry fields on the root Catalog
  and each child link.
- The coverage schema, which defines the coverage index and a coverage
  file for each catalog.
- `portolan_registry:generated` and `portolan_registry:count` on the root.
  These fields replace `generated` and `count` in the raw export.
- `portolan_registry:coverage` on each child link.

### Changed

- `portolan_registry:licenses` now uses an array of `{id, count}` objects.
  The raw export uses an object with one key for each license.
