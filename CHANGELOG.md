# Changelog

All notable changes to this action. Versions follow [semantic versioning](https://semver.org); the `v1` tag always points to the latest `v1.x.y` release.

## [Unreleased]

## [1.2.2] - 2026-12-18

### Changed
- Every Lenz request now sends `X-Lenz-API-Version: 2026-10-11`, as Lenz asks, not only citation checks and reviews with supplied sources. Without the header Lenz answers in the account's default version, which it removes on 2027-02-01.
- The reason Lenz gives for a citation it could not check, or found unsupported, is spelled out in the comment. A site that blocks Lenz's reader (the new reason `blocked`) now reads as such, not as a page with no text.
- README: `fail-on: fix` is the setting Lenz recommends for CI (fix blocks, review is information). The default stays `none`.

### Fixed
- A check Lenz could not finish (`status: failed`) was shown as "to review" or "to fix" from its leftover fields. It is now "Check failed" among the not-checked findings, with Lenz's reason and a note that Lenz refunded its credit. It does not fail the job, and its paragraph is not cached, so the next run checks it again.

## [1.2.1] - 2026-12-14

### Fixed
- `supplied-sources` no longer makes every review fail with HTTP 422: reviews that carry supplied sources now send the `X-Lenz-API-Version: 2026-10-11` header that Lenz requires for them. Reviews without supplied sources are unchanged.

## [1.2.0] - 2026-12-14

### Added
- `max-credits` (default 100): a cap on the Lenz credits one run may spend across all files. Each review is capped at what is left, no new call starts once it is spent, and the comment lists what was not checked.
- Verdict cache (`cache`, default on): verdicts are kept per paragraph and per citation in the PR comment, signed with an HMAC of the Lenz API key. Paragraphs unchanged since the last run reuse their verdicts and are not sent again. New output `cached`.
- `supplied-sources`: glob patterns of repository files sent to Lenz as `supplied_sources` with each review (up to 50 files, 500,000 characters). They are read from the PR base, so a PR cannot vouch for its own claims.
- Rate limits and outages (HTTP 429, 500, 503, 504, dropped connections) are retried up to 4 times, honouring `Retry-After`, with one `Idempotency-Key` per call so a retry cannot start the same review twice.
- An empty Lenz balance (HTTP 402, or a review that failed with `insufficient_credits`) stops the run and says so at the top of the PR comment, with Lenz's link to add credits. A rejected API key does the same.
- A worked demo: `examples/sources/` holds facts about this action, which the self-check sends as supplied sources.

### Changed
- One failing file no longer aborts the run: the error is noted in the comment and the other files are still checked. With `fail-on: fix` or `review`, a run that could not check everything fails.
- The action only reads and updates PR comments written by itself or by people with write access, so a comment that copies its marker cannot hijack it.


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

[Unreleased]: https://github.com/ttsolov/lenz-docs-check/compare/v1.2.2...HEAD
[1.2.2]: https://github.com/ttsolov/lenz-docs-check/compare/v1.2.1...v1.2.2
[1.2.1]: https://github.com/ttsolov/lenz-docs-check/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/ttsolov/lenz-docs-check/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/ttsolov/lenz-docs-check/compare/v1.0.1...v1.1.0
[1.0.1]: https://github.com/ttsolov/lenz-docs-check/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/ttsolov/lenz-docs-check/releases/tag/v1.0.0
