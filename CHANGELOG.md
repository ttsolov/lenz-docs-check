# Changelog

All notable changes to this action. Versions follow [semantic versioning](https://semver.org); the `v1` tag always points to the latest `v1.x.y` release.

## [Unreleased]

## [1.1.0] - 2026-12-13

### Added
- Citations to sources listed at the end of a document (footnotes, reference-style links, numbered References / Sources / Bibliography lists) are paired with the sentence that cites them and checked by Lenz's citation verifier (`POST /check`). A changed source definition re-checks every sentence that cites it. New input `max-citations` (default 10 per file, `0` turns it off).
- The comment shows the cited source, the passage the source actually says, and why a citation could not be checked.

### Fixed
- The citation verdict `Unsupported` was read as ok.

## [1.0.1] - 2026-12-13

First release that works against the real Lenz API. Use this instead of 1.0.0.

### Fixed
- `action.yml` failed to parse, so the action could not start (unquoted colon in the `github-token` description).
- Read the Lenz REST response as it really is: `claims[]` with nested result, assessment and verification, plus `issues[]` keyed by claim index. 1.0.0 assumed the shape of the MCP output and found no claims.
- Charged checks are read from `credits.charged`.
- `docs/**/*.md` now also matches files directly under `docs/`.

### Added
- Outputs `fix`, `review`, `ok` and `checks`, for follow-up steps.
- Triage falls back to the verdict label when Lenz sends no triage, and links use `fact.url`.
- When a completed review yields no claims, the log shows the response's field names, to help a bug report.
- Marketplace branding, a README with a real example, and this changelog.
- The action fact-checks its own `docs/` on pull requests.

## [1.0.0] - 2026-12-13

Broken: `action.yml` does not parse. Do not use.

- First version: checks changed Markdown paragraphs, skips code blocks, maps findings to lines, one updatable PR comment, optional `fail-on`.

[Unreleased]: https://github.com/ttsolov/lenz-docs-check/compare/v1.1.0...HEAD
[1.1.0]: https://github.com/ttsolov/lenz-docs-check/compare/v1.0.1...v1.1.0
[1.0.1]: https://github.com/ttsolov/lenz-docs-check/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/ttsolov/lenz-docs-check/releases/tag/v1.0.0
